"""Unit tests for config, project ownership guards, CLI parsers, and atomic state storage."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from unittest import mock

from gemini_fleet.backend.cli import build_parser as build_backend_parser
from gemini_fleet.backend.dispatch import (
    backend_wipe_account_vm,
    build_vm_wipe_prompt,
    drain_webui_launch_queue,
    enqueue_webui_launch,
    list_queued_webui_launches,
    peek_webui_launch_pacer,
    reserve_webui_launch_slot,
)
from gemini_fleet.backend.state import assert_project_ownership
from gemini_fleet.config import (
    atomic_write_json,
    ensure_project_header,
    extract_project_from_text,
    profile_sort_key,
    read_json,
    sanitize_project_name,
)
from gemini_fleet.panel.controller import build_parser as build_panel_parser
from gemini_fleet.resources.cli import build_parser as build_resources_parser


class ConfigAndStateTests(unittest.TestCase):
    def test_project_name_sanitization(self) -> None:
        self.assertEqual(sanitize_project_name("zed"), "zed")
        self.assertEqual(sanitize_project_name(" my_proj-2.1 "), "my_proj-2.1")
        self.assertIsNone(sanitize_project_name(""))
        self.assertIsNone(sanitize_project_name(None))
        with self.assertRaises(ValueError):
            sanitize_project_name("bad project name!")

    def test_project_header_extraction_and_enforcement(self) -> None:
        self.assertEqual(extract_project_from_text("# Project: zed\n\nhello"), "zed")
        self.assertEqual(extract_project_from_text("\n  # project: Foo_1\nbody"), "Foo_1")
        self.assertIsNone(extract_project_from_text("hello world\n# Project: late"))

        prefixed = ensure_project_header("Run unit tests", "alpha")
        self.assertTrue(prefixed.startswith("# Project: alpha\n\nRun unit tests"))
        self.assertEqual(ensure_project_header("# Project: alpha\nDo X", "alpha"), "# Project: alpha\nDo X")
        with self.assertRaises(RuntimeError):
            ensure_project_header("# Project: beta\nDo X", "alpha")

    def test_profile_natural_sort(self) -> None:
        names = ["gemini10", "gemini2", "gemini0", "gemini1", "alpha"]
        self.assertEqual(sorted(names, key=profile_sort_key), ["alpha", "gemini0", "gemini1", "gemini2", "gemini10"])

    def test_atomic_json_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "sub" / "state.json"
            atomic_write_json(target, {"b": 2, "a": [1, 3]}, sort_keys=True)
            self.assertEqual(read_json(target, None), {"a": [1, 3], "b": 2})
            self.assertEqual(read_json(pathlib.Path(td) / "missing.json", {"x": 1}), {"x": 1})

    def test_project_ownership_fail_closed(self) -> None:
        foreign = {"name": "u0_1", "acct": 0, "project": "pnp"}
        with self.assertRaises(RuntimeError) as ctx:
            assert_project_ownership(foreign, "zed")
        self.assertIn("PROJECT_OWNERSHIP_CONFLICT", str(ctx.exception))

        unnamed = {"name": "u0_2", "acct": 0, "project": None}
        with self.assertRaises(RuntimeError) as ctx2:
            assert_project_ownership(unnamed, "zed", allow_claim_unnamed=False)
        self.assertIn("PROJECT_OWNERSHIP_UNCLAIMED", str(ctx2.exception))

        # Allowed when explicitly claiming unnamed or matching owner
        assert_project_ownership(unnamed, "zed", allow_claim_unnamed=True)
        assert_project_ownership({"name": "u0_3", "acct": 0, "project": "zed"}, "zed")
        assert_project_ownership(foreign, "zed", force=True)

    def test_cli_parsers_accept_all_key_commands(self) -> None:
        b = build_backend_parser()
        args_q = b.parse_args(["quota"])
        self.assertEqual(args_q.cmd, "quota")
        self.assertEqual(args_q.accts, [])
        args_w = b.parse_args(["--project", "zed", "watch", "--daemon", "--reap-idle-colab-secs", "60"])
        self.assertEqual(args_w.project, "zed")
        self.assertTrue(args_w.daemon)
        args_w2 = b.parse_args(["watch", "--project", "alpha", "--daemon"])
        self.assertEqual(args_w2.project, "alpha")
        args_rel = b.parse_args(["--project", "zed", "release", "--wipe-if-empty", "u0", "u2"])
        self.assertEqual(args_rel.cmd, "release")
        self.assertTrue(args_rel.wipe_if_empty)
        self.assertEqual(args_rel.targets, ["u0", "u2"])
        args_wipe = b.parse_args(["--project", "zed", "wipe-vm", "1", "3"])
        self.assertEqual(args_wipe.cmd, "wipe-vm")
        self.assertEqual(args_wipe.accts, [1, 3])
        args_ql = b.parse_args(["--project", "zed", "queue-launch", "jobs.json"])
        self.assertEqual(args_ql.cmd, "queue-launch")
        self.assertEqual(args_ql.jobs_json, "jobs.json")
        args_qs = b.parse_args(["--project", "zed", "queue-status", "--drain-one"])
        self.assertEqual(args_qs.cmd, "queue-status")
        self.assertTrue(args_qs.drain_one)
        args_pr = b.parse_args(["--project", "zed", "prompt", "u0", "hello", "--attach", "a.zip", "--attach", "b.txt"])
        self.assertEqual(args_pr.attachments, ["a.zip", "b.txt"])
        args_nw = b.parse_args(["--project", "zed", "new-worker", "0", "hi", "--attach", "zedc.xz.zip"])
        self.assertEqual(args_nw.attachments, ["zedc.xz.zip"])
        args_up = b.parse_args(["upload", "2", "zedc.xz.zip"])
        self.assertEqual(args_up.cmd, "upload")
        self.assertEqual(args_up.acct, 2)
        self.assertEqual(args_up.file_path, "zedc.xz.zip")

        r = build_resources_parser()
        args_ob = r.parse_args(["onboard", "--json"])
        self.assertEqual(args_ob.subcmd, "onboard")
        self.assertTrue(args_ob.json)
        args_cb = r.parse_args(["colab", "reaper-start", "--idle-secs", "60", "--interval", "15"])
        self.assertEqual(args_cb.colab_action, "reaper-start")

        p = build_panel_parser()
        args_inj = p.parse_args(["--session", "gemini-pool", "inject", "--seed"])
        self.assertEqual(args_inj.cmd, "inject")
        self.assertTrue(args_inj.seed)

    def test_vm_wipe_prompt_and_active_worker_fail_closed_guard(self) -> None:
        prompt = build_vm_wipe_prompt(7)
        self.assertIn("u/7", prompt)
        self.assertIn("rm -rf --one-file-system --preserve-root=all", prompt)
        self.assertIn("The workspace is empty.", prompt)
        self.assertIn("vm-disk-watchdog", prompt)
        # Regression guard: NEVER delete /tmp/shell.sock or run blanket /tmp rm (bricks sandbox shell daemon).
        self.assertIn("/tmp/shell.sock", prompt)
        self.assertIn("! -type s ! -type p ! -name '*.sock' ! -name 'shell*'", prompt)
        self.assertNotIn('find /tmp -mindepth 1 -maxdepth 1 -user "$(id -u)" -exec rm', prompt)

        foreign_active = [{"name": "u7_1", "acct": 7, "project": "pnp", "convId": "abc123"}]
        with mock.patch("gemini_fleet.backend.dispatch.load_sessions_raw", return_value=foreign_active), \
             mock.patch("gemini_fleet.backend.dispatch.backend_new_worker") as mock_new:
            res = backend_wipe_account_vm(7, project="zed")
            self.assertFalse(res["ok"])
            self.assertTrue(res["skipped"])
            self.assertEqual(res["reason"], "ACCOUNT_HAS_ACTIVE_WORKERS")
            mock_new.assert_not_called()

        # Verify save_sessions_raw/load_sessions_raw preserve ephemeralWipe flag on active convIds only.
        from gemini_fleet.backend import state as backend_state
        with tempfile.TemporaryDirectory() as td:
            sf = pathlib.Path(td) / "sessions.json"
            with mock.patch.object(backend_state, "SESSIONS_FILE", sf):
                backend_state.save_sessions_raw([
                    {"name": "u2", "acct": 2, "convId": "deadbeef", "project": "zed", "ephemeralWipe": True},
                    {"name": "u3", "acct": 3, "convId": None, "project": None, "ephemeralWipe": True},
                ])
                loaded = backend_state.load_sessions_raw()
                self.assertEqual(loaded[0].get("ephemeralWipe"), True)
                self.assertNotIn("ephemeralWipe", loaded[1])

    def test_webui_launch_pacer_enforces_per_account_3min_interval_and_parallel_across_accounts(self) -> None:
        from gemini_fleet import config as gf_cfg
        from gemini_fleet.backend import dispatch as gf_disp

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            pacer_file = tdp / "webui_launch_pacer.json"
            lock_file = tdp / "webui_launch_pacer.lock"
            qdir = tdp / "webui_launch_queue"
            clock = [1000.0]
            sleeps: list[float] = []
            gaps = iter([185.5, 194.0, 202.0])

            def fake_now() -> float:
                return clock[0]

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                clock[0] += sec

            def fake_rand(lo: float, hi: float) -> float:
                self.assertGreaterEqual(lo, 180.0)
                self.assertLessEqual(hi, 210.0)
                return next(gaps)

            with mock.patch.object(gf_disp, "WEBUI_LAUNCH_PACER_FILE", pacer_file), \
                 mock.patch.object(gf_cfg, "WEBUI_LAUNCH_LOCK_FILE", lock_file), \
                 mock.patch.object(gf_disp, "webui_launch_lock", side_effect=lambda: gf_cfg.FileLock(lock_file)):
                # First launch on u/0 -> immediate (0s wait)
                s0 = reserve_webui_launch_slot(acct=0, sleep_fn=fake_sleep, now_fn=fake_now, rand_fn=fake_rand, label="u0_job1")
                self.assertEqual(s0["waitedSecs"], 0.0)
                self.assertEqual(s0["nextGapSecs"], 185.5)
                self.assertEqual(sleeps, [])

                # Immediate launch on a DIFFERENT account (u/2) -> ZERO wait (parallel across accounts!)
                clock[0] = 1005.0
                s2 = reserve_webui_launch_slot(acct=2, sleep_fn=fake_sleep, now_fn=fake_now, rand_fn=fake_rand, label="u2_job1")
                self.assertEqual(s2["waitedSecs"], 0.0)
                self.assertEqual(s2["nextGapSecs"], 194.0)
                self.assertEqual(sleeps, [])

                # Second launch on the SAME account (u/0) -> must wait remaining >= 3 min interval
                clock[0] = 1010.0
                s0_b = reserve_webui_launch_slot(acct=0, sleep_fn=fake_sleep, now_fn=fake_now, rand_fn=fake_rand, label="u0_job2")
                self.assertAlmostEqual(s0_b["waitedSecs"], 175.5, places=2)
                self.assertAlmostEqual(sleeps[0], 175.5, places=2)
                self.assertEqual(s0_b["nextGapSecs"], 202.0)

                # Per-account queue drain: u/0 is cooling, u/3 is ready, u/4 is ready -> launches u/3 and u/4 in parallel, defers u/0!
                queued = enqueue_webui_launch(
                    "zed",
                    [
                        {"text": "Task u0", "acct": 0},
                        {"text": "Task u3", "acct": 3},
                        {"text": "Task u4", "acct": 4},
                        {"text": "Task u3 second", "acct": 3},
                    ],
                    queue_dir=qdir,
                )
                self.assertEqual(len(queued), 4)
                self.assertEqual(len(list_queued_webui_launches(project="zed", queue_dir=qdir)), 4)
                self.assertFalse(peek_webui_launch_pacer(acct=0, now_fn=fake_now)["ready"])
                self.assertTrue(peek_webui_launch_pacer(acct=3, now_fn=fake_now)["ready"])

                def fake_claim(proj, reqs, **_kw):
                    a = reqs[0].get("acct")
                    return [{"ok": True, "acct": a, "name": f"u{a}_w1"}]

                with mock.patch.object(gf_disp, "backend_claim_and_start", side_effect=fake_claim) as m_claim:
                    d_par = drain_webui_launch_queue(project="zed", queue_dir=qdir, now_fn=fake_now)
                    self.assertEqual(d_par["launched"], 2)  # u/3 and u/4 launched in parallel!
                    self.assertEqual(d_par["pending"], 2)   # u/0 and 2nd u/3 stay queued!
                    self.assertEqual(m_claim.call_count, 2)

                    # Advance past u/0 cooldown -> u/0 launches cleanly
                    clock[0] = s0_b["nextAllowedTs"] + 1.0
                    d_u0 = drain_webui_launch_queue(project="zed", queue_dir=qdir, now_fn=fake_now)
                    self.assertEqual(d_u0["launched"], 2)  # u/0 and 2nd u/3 both ready now!
                    self.assertEqual(d_u0["pending"], 0)

    def test_scotty_attachment_upload_chunking_and_cache(self) -> None:
        from gemini_fleet.backend import rpc as gf_rpc

        self.assertEqual(gf_rpc.infer_attachment_mime_and_type("zedc.xz.zip"), ("application/zip", "FILE_TYPE_ZIP"))
        self.assertEqual(gf_rpc.infer_attachment_mime_and_type("patch.zed"), ("text/plain", "FILE_TYPE_CODE"))
        self.assertEqual(gf_rpc.infer_attachment_mime_and_type("notes.md"), ("text/plain", "FILE_TYPE_TEXT"))
        self.assertEqual(gf_rpc.infer_attachment_mime_and_type("blob.bin"), ("application/octet-stream", "FILE_TYPE_UNKNOWN"))

        with tempfile.TemporaryDirectory() as td:
            f = pathlib.Path(td) / "zedc.xz.zip"
            f.write_bytes(b"Z" * 150000)
            calls: list[str] = []

            def fake_eval(js: str, timeout: int = 30, retries: int = 0):
                calls.append(js)
                if "await scottyStartSession(" in js:
                    return {"ok": True, "status": 200, "sessionUrl": "https://push.clients6.google.com/upload/?upload_id=abc"}
                is_final = "isFinal: true" in js
                return {"ok": True, "status": 200, "uploadStatus": "final" if is_final else "active", "blobId": "blob_xyz123" if is_final else None}

            gf_rpc._ATTACHMENT_BLOB_CACHE.clear()
            with mock.patch.object(gf_rpc, "check_hub_and_sorry_gate", return_value={"ok": True}), \
                 mock.patch.object(gf_rpc, "ab_eval", side_effect=fake_eval):
                att1 = gf_rpc.backend_upload_attachment(2, f, chunk_bytes=65536)
                self.assertEqual(att1, {
                    "name": "zedc.xz.zip",
                    "blob": {
                        "fileType": "FILE_TYPE_ZIP",
                        "mimeType": "application/zip",
                        "blobId": "blob_xyz123",
                    },
                })
                # 1 start + 3 chunks (65536 + 65536 + 18928) = 4 evals
                self.assertEqual(len(calls), 4)
                # Second call for same (acct, sha256, name) hits cache (0 extra evals)
                att2 = gf_rpc.backend_upload_attachment(2, f, chunk_bytes=65536)
                self.assertEqual(att2, att1)
                self.assertEqual(len(calls), 4)

                # TTL expiry forces fresh upload instead of returning stale Scotty blobId
                clock = [1000.0]
                gf_rpc._ATTACHMENT_BLOB_CACHE.clear()
                calls.clear()
                gf_rpc.backend_upload_attachment(2, f, chunk_bytes=65536, cache_ttl_s=60.0, now_fn=lambda: clock[0])
                self.assertEqual(len(calls), 4)
                clock[0] = 1030.0
                gf_rpc.backend_upload_attachment(2, f, chunk_bytes=65536, cache_ttl_s=60.0, now_fn=lambda: clock[0])
                self.assertEqual(len(calls), 4)
                clock[0] = 1061.0
                gf_rpc.backend_upload_attachment(2, f, chunk_bytes=65536, cache_ttl_s=60.0, now_fn=lambda: clock[0])
                self.assertEqual(len(calls), 8)

    def test_slot_lease_persists_across_pacer_and_blocks_concurrent_claim(self) -> None:
        from gemini_fleet.backend import state as backend_state

        with tempfile.TemporaryDirectory() as td:
            sf = pathlib.Path(td) / "sessions.json"
            now = backend_state.time.time()
            with mock.patch.object(backend_state, "SESSIONS_FILE", sf), \
                 mock.patch.object(backend_state, "load_state", return_value={"convs": {}}):
                backend_state.save_sessions_raw([
                    {
                        "name": "u2_free1",
                        "acct": 2,
                        "convId": None,
                        "project": None,
                        "reservedUntilTs": now + 300.0,
                        "reservedProject": "zed",
                        "leaseToken": "tok_abc",
                    },
                    {
                        "name": "u2_free2",
                        "acct": 2,
                        "convId": None,
                        "project": None,
                        "reservedUntilTs": now - 5.0,
                        "reservedProject": "zed",
                        "leaseToken": "tok_expired",
                    },
                ])
                loaded = backend_state.load_sessions_raw()
                self.assertEqual(loaded[0].get("leaseToken"), "tok_abc")
                self.assertEqual(loaded[0].get("reservedProject"), "zed")
                self.assertTrue(backend_state.slot_has_active_lease(loaded[0]))
                # Expired lease is stripped cleanly
                self.assertNotIn("leaseToken", loaded[1])
                self.assertFalse(backend_state.slot_has_active_lease(loaded[1]))
                # list_free_slots skips actively leased slot
                free = backend_state.list_free_slots(acct=2)
                self.assertEqual([s["name"] for s in free], ["u2_free2"])

    def test_drain_webui_launch_queue_defers_unfilled_and_1095_instead_of_dropping(self) -> None:
        from gemini_fleet.backend import dispatch as gf_disp

        with tempfile.TemporaryDirectory() as td:
            qdir = pathlib.Path(td) / "queue"
            pacer_file = pathlib.Path(td) / "pacer.json"
            enqueue_webui_launch("zed", [{"text": "Job 1"}, {"text": "Job 2"}], queue_dir=qdir)
            with mock.patch.object(gf_disp, "WEBUI_LAUNCH_PACER_FILE", pacer_file), \
                 mock.patch.object(gf_disp, "load_sessions_raw", return_value=[]):
                # 1. no_unnamed_free_worker_available -> stays queued (NOT moved to done/)
                with mock.patch.object(
                    gf_disp,
                    "backend_claim_and_start",
                    return_value=[{"ok": False, "error": "no_unnamed_free_worker_available"}],
                ):
                    r1 = drain_webui_launch_queue(project="zed", queue_dir=qdir)
                    self.assertEqual(r1["launched"], 0)
                    self.assertEqual(r1["deferred"], 1)
                    self.assertEqual(len(list_queued_webui_launches(project="zed", queue_dir=qdir)), 2)

                # 2. Quota 1095 -> stays queued (NOT moved to done/)
                with mock.patch.object(
                    gf_disp,
                    "backend_claim_and_start",
                    return_value=[{"ok": False, "send": {"errSnippet": "error 1095 rate limit"}}],
                ):
                    r2 = drain_webui_launch_queue(project="zed", queue_dir=qdir)
                    self.assertEqual(r2["launched"], 0)
                    self.assertEqual(r2["reason"], "quota_1095")
                    self.assertEqual(len(list_queued_webui_launches(project="zed", queue_dir=qdir)), 2)

                # 3. Bot-gate block -> raises HUB_GATE_BLOCKED and stays queued
                with mock.patch.object(
                    gf_disp,
                    "backend_claim_and_start",
                    return_value=[{"ok": False, "blocked": {"blocked": "http_503"}}],
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        drain_webui_launch_queue(project="zed", queue_dir=qdir)
                    self.assertIn("HUB_GATE_BLOCKED", str(ctx.exception))
                    self.assertEqual(len(list_queued_webui_launches(project="zed", queue_dir=qdir)), 2)

    def test_sorry_503_and_scotty_guards_in_js_and_rpc(self) -> None:
        from gemini_fleet import js_snippets as gf_js
        from gemini_fleet.backend import dispatch as gf_disp
        from gemini_fleet.backend import rpc as gf_rpc
        from gemini_fleet.backend import watcher as gf_watch

        # JS snippet guards: HTTP_503 in batchRpc/gql, redirect: 'manual' in scotty, no acct-0 fallback for acct>0
        self.assertIn("resp.status === 503", gf_js.ACCOUNT_CTX_HELPER_JS)
        self.assertIn("redirect: 'manual'", gf_js.SCOTTY_UPLOAD_HELPER_JS)
        self.assertGreaterEqual(gf_js.SCOTTY_UPLOAD_HELPER_JS.count("redirect: 'manual'"), 3)
        self.assertIn("if (acct === 0)", gf_js.SCOTTY_UPLOAD_HELPER_JS)
        self.assertIn("scotty_cfg_http_", gf_js.SCOTTY_UPLOAD_HELPER_JS)

        # _is_sorry_or_bot_gate catches HTTP 503
        self.assertTrue(gf_disp._is_sorry_or_bot_gate({"status": 503}))
        self.assertTrue(gf_disp._is_sorry_or_bot_gate({"err": "HTTP_503"}))

        # backend_scan raises HUB_GATE_BLOCKED on HTTP 503
        with mock.patch.object(gf_rpc, "check_hub_and_sorry_gate", return_value={"ok": True}), \
             mock.patch.object(gf_rpc, "ab_eval", return_value=[{"name": "u0", "acct": 0, "status": 503, "err": "HTTP_503"}]):
            with self.assertRaises(RuntimeError) as ctx:
                gf_rpc.backend_scan([{"name": "u0", "acct": 0, "convId": "abc"}])
            self.assertIn("HUB_GATE_BLOCKED", str(ctx.exception))

        # Watcher hard bot-gate helper halts daemon mode on sorry_page / 503, not wrong_origin
        self.assertTrue(gf_watch._is_hard_bot_gate_state({"blocked": "sorry_page"}))
        self.assertTrue(gf_watch._is_hard_bot_gate_state({"blocked": "http_503"}))
        self.assertFalse(gf_watch._is_hard_bot_gate_state({"blocked": "wrong_origin"}))
        self.assertTrue(gf_watch._is_bot_gate_exception(RuntimeError("HTTP_503 mid scan")))

    def test_hub_tab_pinning_and_wrong_origin_auto_rebind(self) -> None:
        from gemini_fleet import browser as gf_browser

        tabs = [
            {"tabId": "t1", "targetId": "AAA", "title": "Other", "url": "https://example.com", "keep": "throttled"},
            {"tabId": "t2", "targetId": "BBB", "title": "Gemini", "url": "https://gemini.google.com/u/0/app", "keep": "throttled"},
            {"tabId": "t3", "targetId": "CCC", "title": "Zed · Gemini Fleet Control Panel", "url": "https://gemini.google.com/u/0/app", "keep": "live"},
        ]
        with mock.patch.object(gf_browser, "ab_tab_list", return_value=tabs):
            self.assertEqual(gf_browser.find_hub_tab_target(), "CCC")

        # wrong_origin auto-rebinds + pins to the Fleet Control Panel tab once and succeeds
        eval_seq = iter([
            {"href": "https://other.example", "origin": "https://other.example", "blocked": "wrong_origin"},
            {"href": "https://gemini.google.com/u/0/app", "origin": "https://gemini.google.com", "ok": True},
        ])
        with mock.patch.object(gf_browser, "ab_eval", side_effect=lambda *a, **k: next(eval_seq)), \
             mock.patch.object(gf_browser, "find_hub_tab_target", return_value="CCC"), \
             mock.patch.object(gf_browser, "ab_tab_pin") as mock_pin:
            res = gf_browser.check_hub_and_sorry_gate(wait_reload_secs=2.0)
            self.assertTrue(res.get("ok"))
            mock_pin.assert_called_once_with("CCC", session=gf_browser.BROWSER_SESSION)

        # sorry_page MUST fail closed and NEVER auto-rebind
        with mock.patch.object(gf_browser, "ab_eval", return_value={"blocked": "sorry_page"}), \
             mock.patch.object(gf_browser, "ab_tab_pin") as mock_pin2:
            res2 = gf_browser.check_hub_and_sorry_gate(wait_reload_secs=2.0)
            self.assertEqual(res2.get("blocked"), "sorry_page")
            mock_pin2.assert_not_called()

    def test_worker_history_persists_across_resumes_and_records_actions(self) -> None:
        from gemini_fleet.backend import state as gf_state
        from gemini_fleet.backend import watcher as gf_watch

        # CLI parser accepts log-action
        b = build_backend_parser()
        args_la = b.parse_args(["log-action", "u8_2", "manual_resume", "Clicked continue", "--actor", "user"])
        self.assertEqual(args_la.cmd, "log-action")
        self.assertEqual(args_la.action, "manual_resume")

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            state_f = tdp / "state.json"
            sess_f = tdp / "sessions.json"
            lock_f = tdp / "state.lock"
            with mock.patch.object(gf_state, "STATE_FILE", state_f), \
                 mock.patch.object(gf_state, "SESSIONS_FILE", sess_f), \
                 mock.patch.object(gf_state, "broadcast_panel_sync") as mock_bc, \
                 mock.patch.object(gf_watch, "state_lock", side_effect=lambda: gf_state.state_lock()), \
                 mock.patch("gemini_fleet.config.STATE_LOCK_FILE", lock_f):
                gf_state.save_sessions_raw([{"name": "u8_2", "acct": 8, "convId": "ae1f", "project": "zed"}])
                # Turn 1 finishes needing resume
                gf_watch.classify_and_update_state([{
                    "name": "u8_2",
                    "acct": 8,
                    "convId": "ae1f",
                    "project": "zed",
                    "respId": "r_turn1",
                    "promptHead": "# Project: zed\nSeal src/db",
                    "candState": [2],
                    "stepCount": 2,
                    "lastStep": "Paused after VM reset",
                    "steps": [{"idx": 1, "title": "Clone repo"}, {"idx": 2, "title": "Paused after VM reset"}],
                    "respLen": 45,
                    "respTail": "Reply continue to resume work.",
                    "respFull": "Reply continue to resume work.",
                    "dlUrls": [],
                    "zipNames": [],
                    "tsSec": 1000,
                }])
                # Record a manual resume action
                ev = gf_state.record_conv_action(
                    8,
                    "ae1f",
                    "manual_resume",
                    "Manually clicked Continue after VM pause",
                    actor="user",
                    name="u8_2",
                    project="zed",
                )
                self.assertEqual(ev["action"], "manual_resume")
                mock_bc.assert_called()

                # Turn 2 starts with a BRAND NEW respId — Turn 1 steps & manual action MUST remain in history!
                enriched2 = gf_watch.classify_and_update_state([{
                    "name": "u8_2",
                    "acct": 8,
                    "convId": "ae1f",
                    "project": "zed",
                    "respId": "r_turn2",
                    "promptHead": "Resume — Continue right from your persisted workspace",
                    "candState": [1],
                    "stepCount": 1,
                    "lastStep": "Resuming src/db tests",
                    "steps": [{"idx": 1, "title": "Resuming src/db tests"}],
                    "respLen": 0,
                    "respTail": "",
                    "respFull": "",
                    "dlUrls": [],
                    "zipNames": [],
                    "tsSec": 1100,
                }])
                hist = enriched2[0]["history"]
                turns = [h for h in hist if h["type"] == "turn"]
                acts = [h for h in hist if h["type"] == "action"]
                self.assertEqual([t["respId"] for t in turns], ["r_turn1", "r_turn2"])
                self.assertEqual(len(turns[0]["steps"]), 2)
                self.assertEqual(turns[0]["steps"][0]["title"], "Clone repo")
                self.assertEqual(len(turns[1]["steps"]), 1)
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0]["action"], "manual_resume")
                self.assertEqual(acts[0]["actor"], "user")


if __name__ == "__main__":
    unittest.main()
