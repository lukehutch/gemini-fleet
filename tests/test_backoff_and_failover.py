"""Unit tests for per-worker exponential retry backoff (30s -> 16m) and dead-session failover."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from gemini_fleet.backend import backoff, dispatch, watcher


class BackoffScheduleTests(unittest.TestCase):
    def test_exact_30s_to_16m_schedule(self) -> None:
        self.assertEqual(backoff.retry_backoff_schedule(30, 960), [30, 60, 120, 240, 480, 960])
        self.assertEqual(backoff.format_backoff_duration(30), "30s")
        self.assertEqual(backoff.format_backoff_duration(60), "1m")
        self.assertEqual(backoff.format_backoff_duration(960), "16m")
        self.assertEqual(backoff.format_backoff_duration(95), "1m35s")

    def test_shell_sock_unreachable_escalates_30s_to_16m_then_gives_up(self) -> None:
        t = 1000.0
        rs = None
        observed_delays: list[int] = []
        for idx in range(6):
            row = {
                "respId": f"r_{idx}",
                "kind": "DONE_WAIT",
                "stepCount": 0,
                "respTail": "The sandbox shell daemon is still unreachable (/tmp/shell.sock connection refused), so verify_R2_W07.py can't run.",
            }
            dec, rs = backoff.evaluate_worker_retry_backoff(row, rs, now=t)
            self.assertEqual(dec["action"], "wait_backoff")
            self.assertEqual(dec["reason"], "sandbox_shell_unreachable")
            self.assertEqual(dec["attempt"], idx + 1)
            observed_delays.append(dec["delaySecs"])

            # Still waiting halfway through the delay
            dec_mid, rs = backoff.evaluate_worker_retry_backoff(row, rs, now=t + dec["delaySecs"] / 2.0)
            self.assertEqual(dec_mid["action"], "wait_backoff")

            # Once the delay elapses, retry fires
            t += dec["delaySecs"]
            dec_go, rs = backoff.evaluate_worker_retry_backoff(row, rs, now=t)
            self.assertEqual(dec_go["action"], "retry_now")
            rs = backoff.mark_retry_dispatched(
                rs,
                resp_id=row["respId"],
                now=t,
                delay_secs=dec_go["delaySecs"],
                reason=dec_go["reason"],
            )
            t += 15.0

        self.assertEqual(observed_delays, [30, 60, 120, 240, 480, 960])

        # After the 16-minute retry also fails, worker MUST give up!
        final_row = {
            "respId": "r_final",
            "kind": "DONE_WAIT",
            "stepCount": 0,
            "respTail": "/tmp/shell.sock connection refused",
        }
        dec_end, rs = backoff.evaluate_worker_retry_backoff(final_row, rs, now=t)
        self.assertEqual(dec_end["action"], "give_up")
        self.assertEqual(dec_end["attempts"], 6)
        self.assertEqual(dec_end["maxAttempts"], 6)

    def test_productive_pause_resumes_immediately_and_resets_backoff(self) -> None:
        t = 2000.0
        stuck = {"respId": "r1", "kind": "DONE_RESUME", "stepCount": 0, "respTail": "/tmp/shell.sock refused"}
        dec, rs = backoff.evaluate_worker_retry_backoff(stuck, None, now=t)
        self.assertEqual(dec["action"], "wait_backoff")
        rs = backoff.mark_retry_dispatched(rs, resp_id="r1", now=t + 30, delay_secs=30, reason="sandbox_shell_unreachable")
        self.assertEqual(rs["attempts"], 1)

        productive = {
            "respId": "r2",
            "kind": "DONE_RESUME",
            "stepCount": 14,
            "respTail": "Compiled 12 units cleanly; reply continue to package deliverable.zip.",
        }
        dec2, rs2 = backoff.evaluate_worker_retry_backoff(productive, rs, now=t + 90)
        self.assertEqual(dec2["action"], "retry_now")
        self.assertTrue(dec2["immediate"])
        self.assertEqual(rs2["attempts"], 0)

    def test_repeated_identical_output_enters_backoff(self) -> None:
        t = 3000.0
        r1 = {"respId": "r1", "kind": "DONE_WAIT", "stepCount": 3, "respTail": "Waiting for sandbox verification."}
        dec1, rs1 = backoff.evaluate_worker_retry_backoff(r1, None, now=t)
        self.assertEqual(dec1["action"], "retry_now")
        self.assertTrue(dec1["immediate"])

        # Same tail on a brand-new respId triggers exponential backoff starting at 30s
        r2 = {"respId": "r2", "kind": "DONE_WAIT", "stepCount": 3, "respTail": "Waiting for sandbox verification."}
        dec2, _ = backoff.evaluate_worker_retry_backoff(r2, rs1, now=t + 20)
        self.assertEqual(dec2["action"], "wait_backoff")
        self.assertEqual(dec2["delaySecs"], 30)
        self.assertEqual(dec2["reason"], "repeated_identical_output")

    def test_pick_alternate_free_acct_avoids_failed_accounts(self) -> None:
        entries = [
            {"name": "u0_1", "acct": 0, "convId": None, "project": None},
            {"name": "u1_1", "acct": 1, "convId": "abc", "project": "p1"},
            {"name": "u1_2", "acct": 1, "convId": None, "project": None},
            {"name": "u2_1", "acct": 2, "convId": None, "project": None},
        ]
        # Exclude u/0 -> picks least-loaded u/2 (0 active vs u/1's 1 active)
        self.assertEqual(backoff.pick_alternate_free_acct(entries, [0]), 2)
        # Exclude u/0 and u/2 -> falls back to u/1
        self.assertEqual(backoff.pick_alternate_free_acct(entries, [0, 2]), 1)
        # Exclude all -> None
        self.assertIsNone(backoff.pick_alternate_free_acct(entries, [0, 1, 2]))


class FailoverExecutionTests(unittest.TestCase):
    def test_exhausted_worker_with_origin_spec_reaps_deletes_and_requeues_on_other_acct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_path = pathlib.Path(td) / "events.jsonl"
            row = {
                "name": "u0",
                "acct": 0,
                "convId": "dead1234",
                "project": "octonionic-pnp",
                "respId": "r6",
                "kind": "DONE_WAIT",
                "originSpec": {
                    "text": "# PROJECT: octonionic-pnp\nRun verify_R2_W07.py",
                    "attachments": [],
                    "model": "4 Neon",
                    "effort": "high",
                    "project": "octonionic-pnp",
                    "failedAccts": [],
                    "reruns": 0,
                },
            }
            decision = {"action": "give_up", "attempts": 6, "maxAttempts": 6, "reason": "sandbox_shell_unreachable"}
            rstate = backoff.reset_retry_state()
            rstate["attempts"] = 6
            entries = [
                {"name": "u0", "acct": 0, "convId": "dead1234", "project": "octonionic-pnp"},
                {"name": "u3_free", "acct": 3, "convId": None, "project": None},
            ]
            with (
                mock.patch.object(watcher, "record_conv_action", return_value={"id": "act1", "type": "action", "ts": 1}),
                mock.patch.object(watcher, "load_sessions_raw", return_value=entries),
                mock.patch.object(watcher, "backend_release_workers", return_value=[{"name": "u0", "acct": 0, "ok": True}]) as m_rel,
                mock.patch.object(watcher, "enqueue_webui_launch", return_value=[{"index": 0, "ok": True}]) as m_enq,
            ):
                outcomes, reaped = watcher._handle_exhausted_failover(
                    [(row, decision, rstate)],
                    project="octonionic-pnp",
                    cycle=42,
                    auto_failover=True,
                    max_failover_reruns=2,
                    retry_backoff_max_secs=960,
                    default_model="4 Neon",
                    default_effort="high",
                    events_jsonl=str(ev_path),
                )
            self.assertEqual(reaped, {"u0"})
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["action"], "reaped_and_requeued")
            self.assertEqual(outcomes[0]["targetAcct"], 3)
            m_rel.assert_called_once_with([row], project="octonionic-pnp", delete_remote=True)
            m_enq.assert_called_once()
            enq_req = m_enq.call_args.args[1][0]
            self.assertEqual(enq_req["acct"], 3)
            self.assertEqual(enq_req["excludeAccts"], [0])
            self.assertEqual(enq_req["failoverMeta"]["reruns"], 1)
            ev_lines = [json.loads(line) for line in ev_path.read_text().splitlines() if line.strip()]
            self.assertEqual(ev_lines[0]["event"], "worker_failover_reaped_and_requeued")

    def test_exhausted_worker_without_origin_spec_marks_gave_up_and_stops_retrying(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_path = pathlib.Path(td) / "events.jsonl"
            row = {
                "name": "u0",
                "acct": 0,
                "convId": "legacy123",
                "project": "octonionic-pnp",
                "respId": "r6",
                "kind": "DONE_WAIT",
            }
            decision = {"action": "give_up", "attempts": 6, "maxAttempts": 6, "reason": "sandbox_shell_unreachable"}
            rstate = backoff.reset_retry_state()
            rstate["attempts"] = 6
            rstate["lastEvaluatedRespId"] = "r6"
            with (
                mock.patch.object(watcher, "record_conv_action", return_value={"id": "act1", "type": "action", "ts": 1}),
                mock.patch.object(watcher, "load_state", return_value={"convs": {}}),
                mock.patch.object(watcher, "_persist_retry_state") as m_pers,
            ):
                outcomes, reaped = watcher._handle_exhausted_failover(
                    [(row, decision, rstate)],
                    project="octonionic-pnp",
                    cycle=7,
                    auto_failover=True,
                    max_failover_reruns=2,
                    retry_backoff_max_secs=960,
                    default_model="4 Neon",
                    default_effort="high",
                    events_jsonl=str(ev_path),
                )
            self.assertEqual(reaped, set())
            self.assertEqual(outcomes[0]["action"], "gave_up")
            self.assertEqual(row["kind"], "GAVE_UP")
            self.assertTrue(row["retryState"]["gaveUp"])
            m_pers.assert_called_once()
            # Subsequent evaluation MUST return already_gave_up and never retry again!
            dec_next, _ = backoff.evaluate_worker_retry_backoff(row, row["retryState"], now=999999.0)
            self.assertEqual(dec_next["action"], "already_gave_up")

    def test_resolve_queued_job_respects_exclude_accts(self) -> None:
        entries = [
            {"name": "u0_1", "acct": 0, "convId": None, "project": None},
            {"name": "u4_1", "acct": 4, "convId": None, "project": None},
        ]
        with (
            mock.patch.object(dispatch, "load_sessions_raw", return_value=entries),
            mock.patch.object(dispatch, "peek_webui_launch_pacer", return_value={"ready": True}),
        ):
            acct, ready = dispatch._resolve_queued_job_target_acct(
                {"text": "hi", "excludeAccts": [0]},
                set(),
                lambda: 1000.0,
            )
            self.assertEqual((acct, ready), (4, True))


class MissingDownloadCardTests(unittest.TestCase):
    def test_detect_missing_download_card_ignores_input_attachments(self) -> None:
        row = {
            "kind": "DONE_WAIT",
            "dlUrls": [],
            "zipNames": ["stage2_o3.xz.zip", "w13_bench_sdf_raymarcher_deliverable.zip"],
            "originSpec": {"attachments": ["/tmp/stage2_o3.xz.zip"]},
        }
        self.assertEqual(
            dispatch.detect_missing_download_card_zip(row),
            "w13_bench_sdf_raymarcher_deliverable.zip",
        )

    def test_detect_missing_download_card_negative_controls(self) -> None:
        # Already has a download URL -> not missing
        self.assertIsNone(
            dispatch.detect_missing_download_card_zip({
                "kind": "DONE+DL",
                "dlUrls": ["https://contribution.usercontent.google.com/download?id=1"],
                "zipNames": ["w13_deliverable.zip"],
            })
        )
        # Only mentions input attachment -> not a missing deliverable
        self.assertIsNone(
            dispatch.detect_missing_download_card_zip({
                "kind": "DONE_WAIT",
                "dlUrls": [],
                "zipNames": ["stage2_o3.xz.zip"],
                "originSpec": {"attachments": ["/tmp/stage2_o3.xz.zip"]},
            })
        )
        # Failed turn -> handled as normal failure retry, not missing card
        self.assertIsNone(
            dispatch.detect_missing_download_card_zip({
                "kind": "DONE_WAIT",
                "isFailedTurn": True,
                "dlUrls": [],
                "zipNames": ["w13_deliverable.zip"],
            })
        )

    def test_missing_download_card_prompt_and_watcher_routing(self) -> None:
        row = {
            "name": "b_bloom_cms",
            "kind": "DONE_WAIT",
            "dlUrls": [],
            "zipNames": ["w13_bench_sdf_raymarcher_deliverable.zip"],
            "respLen": 420,
        }
        prompt, action_label, summary = watcher._build_resume_prompt_for_worker(row)
        self.assertEqual(action_label, "auto_nudge_download_card")
        self.assertIn("w13_bench_sdf_raymarcher_deliverable.zip", prompt)
        self.assertIn("downloadable file", prompt.lower())
        self.assertIn("/tmp/shell.sock", prompt)
        self.assertIn("download", summary.lower())

        # Normal paused turn still uses DEFAULT_CONTINUE_PROMPT + auto_resume
        normal_row = {"name": "w1", "kind": "DONE_RESUME", "dlUrls": [], "zipNames": [], "respLen": 200}
        prompt2, action_label2, _ = watcher._build_resume_prompt_for_worker(normal_row)
        self.assertEqual(action_label2, "auto_resume")
        self.assertIn(dispatch.DEFAULT_CONTINUE_PROMPT, prompt2)
        self.assertIn("downloadable file", dispatch.DEFAULT_CONTINUE_PROMPT.lower())


if __name__ == "__main__":
    unittest.main()
