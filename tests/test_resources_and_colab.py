"""Unit tests for packed API keys, Colab output scrubbing, zero-standby reaper & onboarding."""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest import mock

from gemini_fleet.resources import colab as colab_mod
from gemini_fleet.resources import onboard as onboard_mod
from gemini_fleet.resources.profiles import read_env_gemini_api_key_slots, resolve_env_gemini_api_key_secret


class ResourcesAndColabTests(unittest.TestCase):
    def test_packed_env_api_keys_never_leak_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_f = pathlib.Path(td) / ".env"
            env_f.write_text(
                "# Comment line\n"
                "GOOGLE_GEMINI_API_KEY_0=AIzaSySuperSecretValueZero12345\n"
                "export GOOGLE_GEMINI_API_KEY_2='AIzaSySuperSecretValueTwo67890'\n"
                "OTHER_VAR=ignore_me\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                slots = read_env_gemini_api_key_slots(env_f)
                self.assertEqual([s["slot"] for s in slots], ["api0", "api2"])
                serialized = repr(slots)
                self.assertNotIn("AIzaSy", serialized)
                self.assertEqual(resolve_env_gemini_api_key_secret("api0", env_f), "AIzaSySuperSecretValueZero12345")
                self.assertEqual(resolve_env_gemini_api_key_secret("api2", env_f), "AIzaSySuperSecretValueTwo67890")
                self.assertIsNone(resolve_env_gemini_api_key_secret("api1", env_f))

    def test_scrub_colab_output_strips_emails_and_urls(self) -> None:
        raw = (
            "Normal build line ok\n"
            "Signed in as user.secret@example.com\n"
            "Upload failed: https://runtime-proxy.example.com/upload?token=SUPERSECRET\n"
            "Done.\n"
        )
        scrubbed = colab_mod.scrub_colab_output(raw)
        self.assertNotIn("user.secret@example.com", scrubbed)
        self.assertNotIn("SUPERSECRET", scrubbed)
        self.assertIn("<url removed>", scrubbed)
        self.assertIn("Normal build line ok", scrubbed)
        self.assertIn("Done.", scrubbed)

    def test_pmu_forbidden_regex(self) -> None:
        self.assertIsNotNone(colab_mod.PMU_FORBIDDEN_RE.search("ZED_BENCH_REQUIRE_PMU=1 cargo test"))
        self.assertIsNotNone(colab_mod.PMU_FORBIDDEN_RE.search("export ZED_BENCH_REQUIRE_PMU = true"))
        self.assertIsNone(colab_mod.PMU_FORBIDDEN_RE.search("cargo test --workspace"))

    def test_colab_list_sessions_skips_unnamed_question_mark_entries(self) -> None:
        fake_out = (
            "[?] m-hm-euw4c0-abc123 | Hardware: CPU | Shape: High-RAM | Variant: DEFAULT\n"
            "[hm_gemini0_1] m-hm-use1d0-def456 | Hardware: CPU | Shape: High-RAM | Variant: DEFAULT\n"
        )
        m = mock.Mock(returncode=0, stdout=fake_out)
        with mock.patch.object(colab_mod.subprocess, "run", return_value=m):
            self.assertEqual(colab_mod.colab_list_sessions(None), ["hm_gemini0_1"])

    def test_zero_standby_reaper_stops_stale_running_and_spares_live_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof_dir = pathlib.Path(td) / "gemini0"
            prof_dir.mkdir()
            # Stale sessions.json falsely claiming running=true for hm_stale
            (prof_dir / "sessions.json").write_text(
                '{"hm_stale": {"name": "hm_stale", "running": true}, "hm_live": {"name": "hm_live", "running": true}}',
                encoding="utf-8",
            )
            stopped_calls: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: object) -> mock.Mock:
                stopped_calls.append(cmd)
                m = mock.Mock()
                m.returncode = 0
                return m

            def fake_list(pdir: pathlib.Path | None) -> list[str]:
                return ["hm_stale", "hm_live"] if pdir == prof_dir else []

            with (
                mock.patch.object(colab_mod, "colab_list_sessions", side_effect=fake_list),
                mock.patch.object(colab_mod, "load_active_workers", return_value={}),
                mock.patch.object(colab_mod, "scan_live_cli_processes", return_value={"colab:gemini0:hm_live": {"kind": "WORKING"}}),
                mock.patch.object(colab_mod, "load_colab_activity", return_value={}),
                mock.patch.object(colab_mod, "drop_colab_activity"),
                mock.patch.object(colab_mod.subprocess, "run", side_effect=fake_run),
            ):
                stopped = colab_mod.reap_idle_colab_vms([prof_dir], idle_secs=0, force_stop=False, push_panel=False)

            self.assertEqual([s["session"] for s in stopped], ["hm_stale"])
            self.assertEqual(len(stopped_calls), 1)
            self.assertIn("hm_stale", stopped_calls[0])
            self.assertNotIn("hm_live", stopped_calls[0])

    def test_onboarding_plan_lays_out_all_five_resources_and_seven_steps(self) -> None:
        fake_survey = {
            "targetUltraCount": 2,
            "expectedProfiles": ["gemini0", "gemini1"],
            "web": {"accounts": [{"acct": 0, "isUltra": True}]},
            "pi": [{"profile": "gemini0", "oauthReady": True}],
            "piApiEnvSlots": [{"slot": "api0"}],
            "agy": [{"profile": "gemini0", "signedIn": True}],
            "colab": [],
            "setupGaps": [{"service": "colab"}],
            "prioritySummary": {"tier1_webUltraAccounts": 1},
        }
        fake_prereqs = [{"name": "agent-browser", "installed": True, "path": "/usr/bin/agent-browser", "installHint": "", "purpose": ""}]
        with mock.patch.object(onboard_mod, "colab_reaper_status", return_value={"running": False}):
            plan = onboard_mod.build_onboarding_plan(fake_survey, fake_prereqs)
        self.assertEqual(len(plan["resourceCatalog"]), 5)
        self.assertEqual(len(plan["steps"]), 7)
        step3 = next(s for s in plan["steps"] if s["step"] == 3)
        self.assertEqual(step3["missingProfiles"], ["gemini1"])
        step6 = next(s for s in plan["steps"] if s["step"] == 6)
        self.assertEqual(step6["missingProfiles"], ["gemini0", "gemini1"])
        self.assertTrue(any("set-quota-project" in a for a in step6["actions"]))

    def test_colab_panel_refresh_passes_refresh_flag_and_tracks_detached_working(self) -> None:
        from gemini_fleet.resources import probes as probes_mod

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> mock.Mock:
            calls.append(cmd)
            m = mock.Mock()
            m.returncode = 0
            return m

        with (
            mock.patch.object(colab_mod.subprocess, "run", side_effect=fake_run),
            mock.patch.object(colab_mod, "PANEL_REFRESH_STAMP_FILE", pathlib.Path(tempfile.gettempdir()) / "test_panel_refresh.ts"),
        ):
            colab_mod._refresh_panel_resources(async_bg=False)
        self.assertTrue(calls and "--refresh" in calls[0] and "sync-resources" in calls[0])

        now_ts = int(colab_mod.time.time())
        fake_colab = [{
            "profile": "gemini1",
            "hasAdc": True,
            "balanceUnits": 2400.0,
            "usageRatePerHr": 0.26,
            "activeVms": 1,
            "maxHmVms": 5,
            "sessions": [{"name": "zed_seal_opt3_gemini1_1", "accelerator": "NONE", "running": False}],
        }]
        fake_act = {
            "gemini1:zed_seal_opt3_gemini1_1": {
                "profile": "gemini1",
                "session": "zed_seal_opt3_gemini1_1",
                "busy": True,
                "detached": True,
                "pid": os.getpid(),
                "lastActiveTs": now_ts,
                "statusLine": "Detached job active (RUNNING:764)",
            }
        }
        with (
            mock.patch.object(probes_mod, "load_active_workers", return_value={}),
            mock.patch.object(probes_mod, "scan_live_cli_processes", return_value={}),
            mock.patch.object(probes_mod, "load_colab_activity", return_value=fake_act),
        ):
            _, compute = probes_mod._build_worker_boxes(
                expected_profiles=["gemini1"],
                env_api_slots=[],
                pi_res=[],
                agy_res=[],
                colab_res=fake_colab,
                now_ts=now_ts,
            )
        self.assertEqual(len(compute), 1)
        self.assertEqual(compute[0]["kind"], "WORKING")
        self.assertIn("RUNNING:764", compute[0]["statusLine"])

    def test_colab_detached_reaper_does_not_depend_on_local_ppid_and_probes_remote_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof_dir = pathlib.Path(td) / "gemini0"
            prof_dir.mkdir()
            (prof_dir / "sessions.json").write_text('{"hm_det": {"name": "hm_det"}}', encoding="utf-8")
            old_ts = int(colab_mod.time.time()) - 300
            fake_act = {
                "gemini0:hm_det": {
                    "profile": "gemini0",
                    "session": "hm_det",
                    "busy": True,
                    "detached": True,
                    "pid": None,
                    "remotePid": 4242,
                    "lastActiveTs": old_ts,
                    "statusLine": "Detached job active (PID=4242)",
                }
            }
            stop_calls: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: object) -> mock.Mock:
                stop_calls.append(cmd)
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(colab_mod, "colab_list_sessions", side_effect=lambda p: ["hm_det"] if p == prof_dir else []),
                mock.patch.object(colab_mod, "load_active_workers", return_value={}),
                mock.patch.object(colab_mod, "scan_live_cli_processes", return_value={}),
                mock.patch.object(colab_mod, "load_colab_activity", return_value=fake_act),
                mock.patch.object(colab_mod, "colab_probe_remote_pid", return_value=True) as m_probe,
                mock.patch.object(colab_mod, "touch_colab_activity"),
                mock.patch.object(colab_mod, "record_worker_state"),
                mock.patch.object(colab_mod.subprocess, "run", side_effect=fake_run),
            ):
                stopped = colab_mod.reap_idle_colab_vms([prof_dir], idle_secs=60, force_stop=False, push_panel=False)
                self.assertEqual(stopped, [])
                self.assertEqual(stop_calls, [])
                m_probe.assert_called_once_with(prof_dir, "hm_det", 4242)

            # Once remote PID exits, reaper stops the idle VM cleanly.
            with (
                mock.patch.object(colab_mod, "colab_list_sessions", side_effect=lambda p: ["hm_det"] if p == prof_dir else []),
                mock.patch.object(colab_mod, "load_active_workers", return_value={}),
                mock.patch.object(colab_mod, "scan_live_cli_processes", return_value={}),
                mock.patch.object(colab_mod, "load_colab_activity", return_value=fake_act),
                mock.patch.object(colab_mod, "colab_probe_remote_pid", return_value=False),
                mock.patch.object(colab_mod, "drop_colab_activity"),
                mock.patch.object(colab_mod.subprocess, "run", side_effect=fake_run),
            ):
                stopped2 = colab_mod.reap_idle_colab_vms([prof_dir], idle_secs=60, force_stop=False, push_panel=False)
                self.assertEqual([s["session"] for s in stopped2], ["hm_det"])

    def test_refresh_panel_resources_swallows_timeout(self) -> None:
        with (
            mock.patch.object(colab_mod.subprocess, "run", side_effect=colab_mod.subprocess.TimeoutExpired(cmd="panel", timeout=35)),
            mock.patch.object(colab_mod, "PANEL_REFRESH_STAMP_FILE", pathlib.Path(tempfile.gettempdir()) / "test_panel_timeout.ts"),
        ):
            # Must NOT raise TimeoutExpired
            colab_mod._refresh_panel_resources(async_bg=False)

    def test_cmd_dispatch_queues_multi_web_jobs_without_60s_timeout_crash(self) -> None:
        import argparse
        import json
        from gemini_fleet.backend import dispatch as gf_disp
        from gemini_fleet.resources import runners as runners_mod

        with tempfile.TemporaryDirectory() as td:
            jobs_f = pathlib.Path(td) / "jobs.json"
            jobs_f.write_text(json.dumps([
                {"id": "j1", "prompt": "Task 1"},
                {"id": "j2", "prompt": "Task 2"},
            ]), encoding="utf-8")
            fake_survey = {
                "prioritySummary": {
                    "tier1_webUltraAccounts": 2,
                    "tier2a_piApiKeyReady": [],
                    "tier2b_piOAuthReady": [],
                    "tier3_agyQuotaReady": [],
                },
                "envGeminiApiKey": False,
            }
            fake_free = json.dumps([{"name": "u0_1"}, {"name": "u2_1"}])
            args = argparse.Namespace(
                jobs=str(jobs_f),
                skip_web=False,
                max_queue_per_profile=1,
                dry_run=False,
                max_parallel=4,
                cwd=None,
                project="zed",
            )
            with (
                mock.patch.object(runners_mod, "run_survey", return_value=fake_survey),
                mock.patch.object(runners_mod.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=fake_free)) as m_sub,
                mock.patch.object(gf_disp, "enqueue_webui_launch", return_value=[{"ok": True, "queuedFile": "a.json"}, {"ok": True, "queuedFile": "b.json"}]) as m_enq,
                mock.patch.object(gf_disp, "drain_webui_launch_queue", return_value={"launched": 1, "pending": 1}) as m_drain,
            ):
                rc = runners_mod.cmd_dispatch(args)
            self.assertEqual(rc, 0)
            m_enq.assert_called_once()
            m_drain.assert_called_once()
            # Only list-free used subprocess.run (no 60s parallel prompt subprocess storm)
            self.assertEqual(m_sub.call_count, 1)

    def test_prune_stale_active_workers_clears_dead_pids_and_keeps_live(self) -> None:
        import json
        import os
        import time
        from gemini_fleet.resources import profiles as prof_mod

        with tempfile.TemporaryDirectory() as td:
            aw = pathlib.Path(td) / "active_resource_workers.json"
            now = int(time.time())
            aw.write_text(json.dumps({
                "colab:gemini0:dead": {"kind": "WORKING", "pid": 99999999, "updatedTs": now - 500},
                "agy:gemini1": {"kind": "WORKING", "pid": os.getpid(), "updatedTs": now},
                "colab:gemini2:det_gone": {
                    "kind": "WORKING", "detached": True, "profile": "gemini2",
                    "session": "s_gone", "updatedTs": now - 300,
                },
                "colab:gemini3:det_live": {
                    "kind": "WORKING", "detached": True, "profile": "gemini3",
                    "session": "s_live", "updatedTs": now - 300,
                },
            }), encoding="utf-8")
            with mock.patch.object(prof_mod, "ACTIVE_WORKERS_FILE", aw):
                pruned = prof_mod.prune_stale_active_workers({("gemini3", "s_live")}, now_ts=now)
                self.assertEqual(pruned, 2)
                after = json.loads(aw.read_text(encoding="utf-8"))
                self.assertEqual(after["colab:gemini0:dead"]["kind"], "ERROR")
                self.assertIsNone(after["colab:gemini0:dead"]["pid"])
                self.assertEqual(after["agy:gemini1"]["kind"], "WORKING")
                self.assertEqual(after["colab:gemini2:det_gone"]["kind"], "DONE")
                self.assertEqual(after["colab:gemini3:det_live"]["kind"], "WORKING")

    def test_reap_idle_colab_refreshes_panel_when_llm_workers_stale_working(self) -> None:
        import json
        import os
        import time

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            res_f = tdp / "fleet_resources_state.json"
            aw_f = tdp / "active_resource_workers.json"
            fp_f = tdp / "colab_panel_fp.json"
            res_f.write_text(json.dumps({
                "llmWorkers": [{"name": "gemini0", "kind": "WORKING"}],
                "computeWorkers": [],
            }), encoding="utf-8")
            old = time.time() - 120
            os.utime(res_f, (old, old))
            aw_f.write_text(json.dumps({"agy:gemini0": {"kind": "DONE", "pid": None}}), encoding="utf-8")
            fp_f.write_text(json.dumps({"fp": [], "ts": old}), encoding="utf-8")

            with (
                mock.patch.object(colab_mod, "RESOURCES_STATE_FILE", res_f),
                mock.patch.object(colab_mod, "ACTIVE_WORKERS_FILE", aw_f),
                mock.patch.object(colab_mod, "COLAB_PANEL_FP_FILE", fp_f),
                mock.patch.object(colab_mod, "prune_stale_active_workers", return_value=0),
                mock.patch.object(colab_mod, "_refresh_panel_resources") as m_ref,
            ):
                colab_mod.reap_idle_colab_vms([], idle_secs=60, force_stop=False, push_panel=True)
            m_ref.assert_called_once()

    def test_run_agy_and_pi_refresh_panel_on_start_and_unthrottled_finish(self) -> None:
        from gemini_fleet.resources import runners as runners_mod

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            prof_dir = tdp / "gemini0"
            prof_dir.mkdir()
            with (
                mock.patch.object(runners_mod, "AGY_PROFILES_DIR", tdp),
                mock.patch.object(runners_mod, "record_worker_state"),
                mock.patch.object(runners_mod, "_run_pgroup", return_value=(0, "ok", "")),
                mock.patch.object(runners_mod, "_refresh_panel_resources") as m_ref,
            ):
                res = runners_mod.run_agy_session("gemini0", "hi", force=True)
            self.assertTrue(res["ok"])
            self.assertEqual(m_ref.call_count, 2)
            self.assertEqual(m_ref.call_args_list[0].kwargs, {"async_bg": True})
            self.assertEqual(m_ref.call_args_list[1].kwargs, {"async_bg": True, "min_interval_s": 0.0})

    def test_probe_web_accounts_tier_classification(self) -> None:
        import json
        from gemini_fleet.resources import probes as probes_mod

        fake_quota = [
            {
                "acct": 0,
                "status": 200,
                "subscriptionTier": "TIER0",
                "isDasherAccount": False,
                "pools": [
                    {"poolType": "GXU_FIVE_HOURLY", "percentageUsed": 0.0},
                    {"poolType": "GXU_WEEKLY", "percentageUsed": 0.1},
                ],
            },
            {
                "acct": 1,
                "status": 200,
                "subscriptionTier": "TIER1",
                "isDasherAccount": False,
                "pools": [{"poolType": "GXU_WEEKLY", "percentageUsed": 0.2}],
            },
            {
                "acct": 2,
                "status": 200,
                "subscriptionTier": "TIER2",
                "isDasherAccount": False,
                "pools": [
                    {"poolType": "GXU_FIVE_HOURLY", "percentageUsed": 0.25},
                    {"poolType": "GXU_WEEKLY", "percentageUsed": 0.5},
                ],
            },
            {
                "acct": 3,
                "status": 200,
                "subscriptionTier": None,
                "isDasherAccount": True,
                "pools": [],
            },
            {
                "acct": 4,
                "status": 200,
                "subscriptionTier": "",
                "isDasherAccount": False,
                "pools": [{"poolType": "GXU_WEEKLY", "percentageUsed": 0.0}],
            },
        ]
        m_run = mock.Mock(returncode=0, stdout=json.dumps(fake_quota))
        with mock.patch.object(probes_mod.subprocess, "run", return_value=m_run):
            res = probes_mod.probe_web_accounts(live=True)

        self.assertEqual(res["source"], "live_quota")
        by_acct = {a["acct"]: a for a in res["accounts"]}
        self.assertFalse(by_acct[0]["isUltra"])
        self.assertEqual(by_acct[0]["plan"], "Standard")
        self.assertEqual(by_acct[0]["maxWorkers"], 0)

        self.assertFalse(by_acct[1]["isUltra"])
        self.assertEqual(by_acct[1]["plan"], "AI Pro")
        self.assertEqual(by_acct[1]["maxWorkers"], 0)

        self.assertTrue(by_acct[2]["isUltra"])
        self.assertEqual(by_acct[2]["plan"], "AI Ultra")
        self.assertEqual(by_acct[2]["maxWorkers"], 15)
        self.assertEqual(by_acct[2]["pct5h"], 25.0)
        self.assertEqual(by_acct[2]["pctWeekly"], 50.0)

        self.assertFalse(by_acct[3]["isUltra"])
        self.assertEqual(by_acct[3]["plan"], "Workspace")
        self.assertEqual(by_acct[3]["maxWorkers"], 0)

        # Legacy payload without explicit subscriptionTier still falls back to has_gxu
        self.assertTrue(by_acct[4]["isUltra"])
        self.assertEqual(by_acct[4]["plan"], "AI Ultra")
        self.assertEqual(by_acct[4]["maxWorkers"], 15)

    def test_backend_quota_fingerprint_is_order_and_credit_independent(self) -> None:
        import json
        import re
        import shutil
        import subprocess
        from gemini_fleet.backend import rpc as rpc_mod

        captured_js: list[str] = []

        def fake_eval(js: str, timeout: int = 45) -> list[dict[str, object]]:
            captured_js.append(js)
            return []

        with mock.patch.object(rpc_mod, "ab_eval", side_effect=fake_eval):
            rpc_mod.backend_quota()

        self.assertEqual(len(captured_js), 1)
        js_src = captured_js[0]
        self.assertIn("seenFps", js_src)
        self.assertIn(".sort(", js_src)

        node = shutil.which("node")
        if node:
            m = re.search(r"(const fingerprint = .*?\n  \};\n)", js_src, re.S)
            self.assertIsNotNone(m)
            fn_src = m.group(1)
            harness = (
                fn_src
                + """
const poolsA = [
  { poolType: 'GXU_WEEKLY', remainingCredits: 12000, percentageUsed: 0.1, gxu: { windowRefreshesAt: '2026-12-26T07:16:55.000000Z' } },
  { poolType: 'BOUNDED_CAP_DAILY', remainingCredits: 50, percentageUsed: 0.0 },
  { poolType: 'GXU_FIVE_HOURLY', remainingCredits: 600, percentageUsed: 0.0, gxu: { windowRefreshesAt: '2026-12-23T22:00:00.000000Z' } },
];
const poolsB_reordered_burned = [
  { poolType: 'GXU_FIVE_HOURLY', remainingCredits: 580, percentageUsed: 0.03, gxu: { windowRefreshesAt: '2026-12-23T22:00:00.000000Z' } },
  { poolType: 'BOUNDED_CAP_DAILY', remainingCredits: 49, percentageUsed: 0.02 },
  { poolType: 'GXU_WEEKLY', remainingCredits: 11980, percentageUsed: 0.11, gxu: { windowRefreshesAt: '2026-12-26T07:16:55.000000Z' } },
];
const poolsC_other_acct = [
  { poolType: 'GXU_WEEKLY', remainingCredits: 46000, percentageUsed: 0.05, gxu: { windowRefreshesAt: '2026-12-29T18:10:00.000000Z' } },
  { poolType: 'GXU_FIVE_HOURLY', remainingCredits: 4000, percentageUsed: 0.01, gxu: { windowRefreshesAt: '2026-12-23T23:30:00.000000Z' } },
];
const noTsA = [
  { poolType: 'B_POOL', remainingCredits: 100, percentageUsed: 0.0 },
  { poolType: 'A_POOL', remainingCredits: 50, percentageUsed: 0.0 },
];
const noTsA_reordered = [
  { poolType: 'A_POOL', remainingCredits: 50, percentageUsed: 0.0 },
  { poolType: 'B_POOL', remainingCredits: 100, percentageUsed: 0.0 },
];
const noTsB_diff = [
  { poolType: 'A_POOL', remainingCredits: 25, percentageUsed: 0.5 },
  { poolType: 'B_POOL', remainingCredits: 100, percentageUsed: 0.0 },
];
console.log(JSON.stringify({
  sameReordered: fingerprint('TIER0', false, poolsA) === fingerprint('TIER0', false, poolsB_reordered_burned),
  diffAcct: fingerprint('TIER0', false, poolsA) !== fingerprint('TIER2', false, poolsC_other_acct),
  noTsSame: fingerprint('TIER0', false, noTsA) === fingerprint('TIER0', false, noTsA_reordered),
  noTsDiff: fingerprint('TIER0', false, noTsA) !== fingerprint('TIER0', false, noTsB_diff),
}));
"""
            )
            r = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
            out = json.loads(r.stdout)
            self.assertTrue(out["sameReordered"])
            self.assertTrue(out["diffAcct"])
            self.assertTrue(out["noTsSame"])
            self.assertTrue(out["noTsDiff"])


if __name__ == "__main__":
    unittest.main()
