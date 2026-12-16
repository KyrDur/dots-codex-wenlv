"""Real filesystem checks. No login, private identity, mailbox or network required."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "wenlv-h5-contests"
with patch.object(sys, "path", [str(SOURCE / "scripts")] + sys.path), \
        patch.object(sys, "dont_write_bytecode", True):
    import connect


class FirstRun(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        WENLV_PRODUCTION_ROOT=str(self.home / "uninitialized"))
        for var in ("CODEX_HOME", "PYTHONPATH", "PYTHONHOME"):
            self.env.pop(var, None)
        self.root = self.home / "审阅 副本"
        shutil.copytree(SOURCE, self.root, ignore=shutil.ignore_patterns("__pycache__"))

    def call(self, name, *args, code=0, data=None):
        cmd = [sys.executable, "-B", "-X", "utf8", str(self.root / "scripts" / (name + ".py")), *args]
        result = subprocess.run(cmd, input=json.dumps(data), encoding="utf-8", capture_output=True,
                                timeout=30, env=self.env, cwd=self.home)
        self.assertEqual(result.returncode, code, result.stderr[:250])
        return result.stdout

    def test_user_entry_points_start_work_in_one_message(self):
        phrase = (SOURCE.parent / "新用户启动词.txt").read_text(encoding="utf-8").strip()
        self.assertEqual("用这个包找比赛，合适的就让 Codex 做作品。", phrase)
        for file in (SOURCE.parent / "README.md", SOURCE.parent / "docs/使用与验收.md",
                     SOURCE / "START_HERE.md", SOURCE / "SKILL.md"):
            self.assertIn(phrase, file.read_text(encoding="utf-8"))
        self.assertIn("--work", self.call("connect", "start", "--help"))
        for flag in ("--verify", "--work", "--native-available"):
            self.assertIn(flag, self.call("connect", "guide", "--help"))
        self.assertIn("--ticket", self.call("connect", "resume", "--help"))
        self.call("connect", "guide", "--work", "--verify", code=2)
        self.call("connect", "resume", "--ticket", "invalid", "--work", code=2)
        self.assertFalse((self.home / ".wenlv-runtime").exists())

    def test_status_when_runtime_absent(self):
        result = json.loads(self.call("connect", "status", code=2))
        self.assertFalse(result["ready"])
        self.assertFalse((self.home / ".wenlv-runtime").exists())
        self.assertFalse((self.home / "uninitialized").exists())

    def test_recovery_precedes_new_dispatch_without_granting_authority(self):
        for state, ready, pending, action in (
                ("native_task_required", False, False, "screen_only"),
                ("previously_verified", False, False, "check_existing"),
                ("verified", True, True, "review_existing"),
                ("verified", True, False, "screen_and_dispatch")):
            with self.subTest(state=state, pending=pending):
                queue = dict(accepted_count=1, in_flight=pending)
                result = dict(state=state, ready=ready, queue=queue)
                dot = connect.next_for_dot(result)
                self.assertEqual("scripts/production.py handoff", dot["recovery"])
                self.assertTrue(dot["instruction"].startswith("先在原制作库"))
                self.assertEqual(dot["action"], action)
                self.assertEqual("find_and_make_once", dot["scope"])
                self.assertFalse(dot["grants_outbound"] or dot["grants_schedule"])
                queue["accepted_count"] = 0
                self.assertNotIn("recovery", connect.next_for_dot(result))

    def test_invalid_manifest_prevents_auto_install(self):
        p = self.root / "SHA256SUMS"
        p.write_bytes(p.read_bytes().split(b"\n", 1)[1])
        self.call("connect", "start", code=1)
        self.assertFalse((self.home / ".wenlv-runtime").exists())
        self.assertFalse((self.home / "uninitialized").exists())

    def test_quick_check_cannot_report_a_connection(self):
        with patch.dict(self.env, PATH=""):
            state = json.loads(self.call("check"))
        self.assertTrue(state["python_ready"])
        self.assertFalse(state["ready"])
        self.assertFalse(state["browser_verified"])
        self.assertFalse(state["codex_verified"])

    def test_empty_fields_allowed_for_initial_binding_only(self):
        # Only an ephemeral account identifier. Never import a real profile.
        data = {"account": "local:" + self.home.name}
        result = json.loads(self.call("profile", "init", "--stdin-json", data=data))
        self.assertEqual(result["available"], [])
        self.assertEqual(json.loads(self.call("profile", "status", "--stdin-json", data=data)), result)
        self.call("profile", "update", "--stdin-json", data=data, code=2)
        self.call("profile", "init", "--stdin-json", data=data, code=1)
        not_mine = hashlib.sha256(self.root.name.encode()).hexdigest()
        self.call("ledger", "--home", result["home"], "--account-sha256", not_mine, "status", code=1)

    def test_current_release_has_instructions_and_no_runtime_files(self):
        names = [line.split("  ", 1)[1] for line in (self.root / "SHA256SUMS").read_text().splitlines()]
        for required in ("START_HERE.md", "scripts/connect.py", "scripts/onboarding.py", "scripts/archive.py",
                         "scripts/mail_guard.py", "scripts/workbook.mjs", "references/mail.md"):
            self.assertIn(required, names)
        for name in names:
            if name != "scripts/workbook.mjs":
                self.assertIn(Path(name).suffix, (".py", ".txt", ".md"))


if __name__ == "__main__":
    unittest.main()
