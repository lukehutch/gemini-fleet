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

    def test_node_syntax_check_if_available(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        r = subprocess.run([node, "--check", str(REPO_ROOT / "gemini_fleet_panel.js")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, msg=r.stderr)


if __name__ == "__main__":
    unittest.main()
