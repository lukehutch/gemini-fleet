"""Static audits for panel bundle integrity, CSP Trusted-Types safety, JS/Python/Bash syntax."""

from __future__ import annotations

import pathlib
import py_compile
import shutil
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class PanelAndRepoIntegrityTests(unittest.TestCase):
    def test_panel_bundle_in_sync_and_trusted_types_safe(self) -> None:
        r = subprocess.run(
            [sys.executable, str(REPO_ROOT / "panel" / "build.py"), "--check"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, msg=f"panel/build.py --check failed:\n{r.stdout}\n{r.stderr}")

    def test_sandbox_mbx_env_bash_syntax(self) -> None:
        r = subprocess.run(["bash", "-n", str(REPO_ROOT / "sandbox_mbx_env.sh")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, msg=r.stderr)

    def test_all_python_files_compile_cleanly(self) -> None:
        py_files = [
            p for p in REPO_ROOT.rglob("*.py")
            if "__pycache__" not in p.parts
        ]
        self.assertGreaterEqual(len(py_files), 15)
        for p in py_files:
            py_compile.compile(str(p), doraise=True)

    def test_skill_and_readme_present_with_required_sections(self) -> None:
        skill = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("First-Time Invocation", skill)
        self.assertIn("15", skill)
        self.assertIn("Allocation refused (precondition failed)", skill)
        self.assertIn("O_TMPFILE", skill)
        self.assertIn("set-quota-project", skill)
        self.assertIn("15", readme)
        self.assertIn("ZERO-STANDBY", readme.upper())
        self.assertIn("O_TMPFILE", readme)
        self.assertIn("fleet_resources.py onboard", readme)

    def test_panel_always_auto_approves_without_checkbox_and_denies_drive(self) -> None:
        bundle = (REPO_ROOT / "gemini_fleet_panel.js").read_text(encoding="utf-8")
        self.assertNotIn("Auto-Approve confirmations", bundle)
        self.assertNotIn("state.settings.autoApprove", bundle)
        self.assertIn("Auto-denied Google Drive/Apps connector", bundle)

    def test_inspect_modal_and_backend_preserve_all_steps(self) -> None:
        bundle = (REPO_ROOT / "gemini_fleet_panel.js").read_text(encoding="utf-8")
        rpc_py = (REPO_ROOT / "gemini_fleet" / "backend" / "rpc.py").read_text(encoding="utf-8")
        state_py = (REPO_ROOT / "gemini_fleet" / "backend" / "state.py").read_text(encoding="utf-8")
        watcher_py = (REPO_ROOT / "gemini_fleet" / "backend" / "watcher.py").read_text(encoding="utf-8")
        self.assertNotIn("steps.slice(-40)", bundle)
        self.assertIn("Array.isArray(it.steps)", bundle)
        self.assertIn("pollAllSessions(key)", bundle)
        self.assertIn("fetchSessionFullHistory(key)", bundle)
        self.assertIn("displaySteps.push({ idx: reportedCount, title: s.lastStep })", bundle)
        self.assertIn("archiveCurrentTurn(", bundle)
        self.assertIn("mergeWorkerHistory(", bundle)
        self.assertIn("Worker History & Action Log", bundle)
        self.assertIn("+ Manual Resume", bundle)
        self.assertNotIn("Current Turn Status Updates", bundle)
        self.assertIn("histTop", bundle)
        self.assertIn("::-webkit-scrollbar", bundle)
        self.assertLess(bundle.index("className: 'zf-hist-list'"), bundle.index("className: 'zf-hist-note-row'"))
        self.assertIn("rawSteps.map", rpc_py)
        self.assertIn('"steps":', state_py)
        self.assertIn('"history": merged_history', state_py)
        self.assertIn('"steps": steps', watcher_py)
        self.assertIn("archive_turn_into_history", watcher_py)

    def test_backend_scan_fstring_renders_valid_js(self) -> None:
        from unittest import mock
        from gemini_fleet.backend import rpc

        captured: list[str] = []

        def fake_ab_eval(js: str, timeout: int = 60, **_kw):
            captured.append(js)
            return [{"name": "u0", "acct": 0, "convId": "abc123", "status": 200, "stepCount": 1, "steps": [{"idx": 1, "title": "hi"}]}]

        with mock.patch.object(rpc, "check_hub_and_sorry_gate", return_value={"ok": True}), \
             mock.patch.object(rpc, "ab_eval", side_effect=fake_ab_eval):
            rows = rpc.backend_scan([{"name": "u0", "acct": 0, "convId": "abc123"}], spacing_ms=100)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(captured), 1)
        self.assertIn("idx: idx + 1", captured[0])

    def test_free_slots_hidden_by_default_with_toggle_button(self) -> None:
        bundle = (REPO_ROOT / "gemini_fleet_panel.js").read_text(encoding="utf-8")
        self.assertIn("showFreeSlots: false", bundle)
        self.assertIn("'Show free slots'", bundle)
        self.assertIn("'Hide free slots'", bundle)

    def test_status_refresh_on_install_and_pending_downloads_never_dropped(self) -> None:
        import contextlib
        import json
        import tempfile
        from unittest import mock

        from gemini_fleet.backend import state as bstate
        from gemini_fleet.backend import watcher as bwatch
        from gemini_fleet.panel import controller as pctrl

        bundle = (REPO_ROOT / "gemini_fleet_panel.js").read_text(encoding="utf-8")
        skill = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("pollAllSessions(null, { force: true })", bundle)
        self.assertIn("keepPendingDl", bundle)
        self.assertIn("effDlUrls", bundle)
        self.assertIn("Pending downloads are NEVER dropped", skill)
        self.assertIn("automatically refreshes the live status of ALL tracked workers", skill)

        dl_url = "https://contribution.usercontent.google.com/download?c=test123&authuser=2"
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            sf = tdp / "state.json"
            sessf = tdp / "sessions.json"
            rf = tdp / "roster.json"
            sessf.write_text(json.dumps({
                "sessions": [{"acct": 2, "convId": "abc123", "name": "w_dl", "project": "zed"}]
            }), encoding="utf-8")

            with mock.patch.object(bstate, "STATE_FILE", sf), \
                 mock.patch.object(bstate, "SESSIONS_FILE", sessf), \
                 mock.patch.object(bwatch, "state_lock", contextlib.nullcontext), \
                 mock.patch.object(pctrl, "STATE_FILE", sf), \
                 mock.patch.object(pctrl, "SESSIONS_FILE", sessf), \
                 mock.patch.object(pctrl, "ROSTER_FILE", rf):
                # 1. Fresh scan discovers a newly finished DONE+DL task (not yet downloaded/acked)
                res1 = bwatch.classify_and_update_state([{
                    "acct": 2,
                    "convId": "abc123",
                    "name": "w_dl",
                    "project": "zed",
                    "respId": "r_done1",
                    "candState": [2],
                    "stepCount": 14,
                    "lastStep": "Finished packaging",
                    "dlUrls": [dl_url],
                    "zipNames": ["deliverable.zip"],
                    "respTail": "Done.",
                }])
                self.assertEqual(res1[0]["kind"], "DONE+DL")
                self.assertFalse(res1[0]["isAcked"])
                self.assertEqual(res1[0]["dlUrls"], [dl_url])

                # 2. Subsequent partial/glitched refresh for the SAME respId with empty dlUrls MUST NOT drop the download!
                res2 = bwatch.classify_and_update_state([{
                    "acct": 2,
                    "convId": "abc123",
                    "name": "w_dl",
                    "project": "zed",
                    "respId": "r_done1",
                    "candState": [2],
                    "stepCount": 14,
                    "lastStep": "Finished packaging",
                    "dlUrls": [],
                    "zipNames": [],
                    "respTail": "Done.",
                }])
                self.assertEqual(res2[0]["kind"], "DONE+DL")
                self.assertFalse(res2[0]["isAcked"])
                self.assertEqual(res2[0]["dlUrls"], [dl_url])
                self.assertEqual(res2[0]["zipNames"], ["deliverable.zip"])

                # 3. Transient RPC error MUST NOT drop the pending download either!
                res3 = bwatch.classify_and_update_state([{
                    "acct": 2,
                    "convId": "abc123",
                    "name": "w_dl",
                    "project": "zed",
                    "err": "transient timeout",
                }])
                self.assertEqual(res3[0]["kind"], "DONE+DL")
                self.assertEqual(res3[0]["dlUrls"], [dl_url])

                # 4. collect_seed_sessions MUST forward dlUrls and zipNames to the installed panel!
                seeded = pctrl.collect_seed_sessions()
                self.assertEqual(len(seeded), 1)
                self.assertEqual(seeded[0]["kind"], "DONE+DL")
                self.assertEqual(seeded[0]["dlUrls"], [dl_url])
                self.assertEqual(seeded[0]["zipNames"], ["deliverable.zip"])
                self.assertIsNone(seeded[0]["ackedRespId"])

                # 5. push_state_to_panel MUST fall back to persisted dlUrls when caller passes bare row!
                captured_js: list[str] = []
                with mock.patch.object(bstate, "ab_eval", side_effect=lambda js, **_kw: captured_js.append(js) or {"ok": True}):
                    bstate.push_state_to_panel([{"acct": 2, "convId": "abc123", "name": "w_dl", "project": "zed"}])
                self.assertEqual(len(captured_js), 1)
                self.assertIn(dl_url, captured_js[0])
                self.assertIn("deliverable.zip", captured_js[0])

    def test_node_syntax_check_if_available(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        r = subprocess.run([node, "--check", str(REPO_ROOT / "gemini_fleet_panel.js")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, msg=r.stderr)


if __name__ == "__main__":
    unittest.main()
