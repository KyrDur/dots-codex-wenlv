"""Exercise only isolated local locks. No mailbox, contact information or contest records."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "wenlv-h5-contests" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path), patch.object(sys, "dont_write_bytecode", True):
    import mail_guard

SCRIPT = SCRIPTS / "mail_guard.py"
EVENT = ("--event-sha256", sha256(SCRIPT.read_bytes()).hexdigest())
CHECKS = ("--authorized", "--running-confirmed", "--history-checked")


class MailGuard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "邮件"
        self.db = self.home / "mail_guard.sqlite3"
        self.account = sha256(os.fsencode(self.root)).hexdigest()
        self.args = ["--home", str(self.home), "--account-sha256", self.account]
        self.recipient = ("--recipient-sha256", self.account)
        self.claim = ("claim", *EVENT, *CHECKS, *self.recipient)

    def cli(self, *argv, ok=True, prefix=None):
        proc = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *(prefix or self.args), *argv],
                              capture_output=True, encoding="utf-8", timeout=40)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        if ok:
            return json.loads(proc.stdout)
        self.assertFalse(proc.stdout)
        self.assertNotIn(str(self.root), proc.stderr)
        self.assertNotIn(self.account, proc.stderr)

    def init(self):
        self.assertEqual(self.cli("init", "--confirmed-new"), dict(initialized=True, send_once=False))

    def test_explicit_initialization_and_account(self):
        self.assertFalse(self.cli("status")["initialized"])
        self.cli(*self.claim, ok=False)
        self.cli("init", ok=False)
        self.assertFalse(self.home.exists())
        self.init()
        self.cli("init", "--confirmed-new", ok=False)
        before = self.db.read_bytes()
        if hasattr(os, "getuid"):
            for path in (self.home, self.db):
                self.assertFalse(path.stat().st_mode & 0o077)
        self.assertNotIn(os.fsencode(self.root), before)
        self.cli("status", ok=False, prefix=[*self.args[:-1], EVENT[1]])
        self.cli("claim", *EVENT, *CHECKS, "--recipient-sha256", EVENT[1],
                 ok=False, prefix=[*self.args[:-1], EVENT[1]])
        self.assertEqual(self.cli("status")["notices"], [])
        self.assertEqual(self.db.read_bytes(), before)
        self.db.unlink()
        self.cli(*self.claim, ok=False)
        self.assertFalse(self.db.exists())

    def test_checks_before_claim(self):
        self.init()
        for omitted in CHECKS:
            self.cli(*(arg for arg in self.claim if arg != omitted), ok=False)
        self.cli("claim", *EVENT, *CHECKS, "--recipient-sha256", EVENT[1], ok=False)
        self.cli(*self.claim, *self.recipient, ok=False)
        self.cli("claim", "--event-sha256", str(self.root), *CHECKS, *self.recipient, ok=False)
        self.cli(*self.claim, "--daily", datetime.now(mail_guard.BEIJING).date().isoformat(), ok=False)
        self.assertEqual(self.cli("status", *EVENT)["state"], "unclaimed")
        self.assertNotIn(os.fsencode(self.root), self.db.read_bytes())

    def test_atomic_claim_survives_restart(self):
        self.init()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.cli(*self.claim), range(12)))
        self.assertEqual(sum(result["send_once"] for result in results), 1)
        self.assertEqual({result["state"] for result in results}, {"unknown"})
        self.assertEqual(len({result["claimed_at"] for result in results}), 1)
        self.assertEqual(len(self.cli("status")["notices"]), 1)
        retry = self.cli(*self.claim)
        self.assertFalse(retry["send_once"])
        self.assertEqual(retry, self.cli("status", *EVENT))

    def test_independent_proofs_are_immutable(self):
        self.init()
        sent = sha256(self.db.read_bytes()).hexdigest()
        self.cli("record", *EVENT, "--sent-sha256", sent, ok=False)
        self.assertTrue(self.cli(*self.claim)["send_once"])
        received = sha256(self.db.read_bytes()).hexdigest()
        args = ("record", *EVENT, "--sent-sha256", sent)
        result = self.cli(*args)
        self.assertEqual(result["sent_sha256"], sent)
        self.assertEqual(result["state"], "sent")
        self.assertIsNone(result["received_sha256"])
        self.assertFalse(result["send_once"])
        self.assertEqual(self.cli(*args), result)
        self.cli("record", *EVENT, "--sent-sha256", received, ok=False)
        self.cli("record", *EVENT, "--received-sha256", sent, ok=False)
        both = self.cli("record", *EVENT, "--received-sha256", received)
        self.assertEqual(both["received_sha256"], received)
        self.assertEqual(both["sent_sha256"], sent)
        self.assertEqual(self.cli(*self.claim), both)

    def test_receipt_alone_never_supplies_sent_proof(self):
        self.init()
        self.cli(*self.claim)
        received = sha256(self.db.read_bytes()).hexdigest()
        result = self.cli("record", *EVENT, "--received-sha256", received)
        self.assertEqual(result["received_sha256"], received)
        self.assertIsNone(result["sent_sha256"])
        self.assertEqual(result["state"], "unknown")
        self.assertFalse(result["send_once"])
        self.assertEqual(self.cli(*self.claim), result)

    def test_incomplete_database_cannot_be_reinitialized_or_used(self):
        self.init()
        self.cli(*self.claim)
        damaged = self.db.read_bytes()[:32]
        self.db.write_bytes(damaged)
        self.cli("init", "--confirmed-new", ok=False)
        self.cli("status", ok=False)
        self.cli(*self.claim, ok=False)
        self.assertEqual(self.db.read_bytes(), damaged)

    def test_beijing_window_and_distinct_keys(self):
        self.init()
        evening = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        key = ("--daily", evening.date().isoformat())
        cmd = [*self.args, "claim", *key, *CHECKS, *self.recipient]
        with patch.object(mail_guard, "datetime") as clock:
            clock.now.side_effect = lambda tz: (evening - timedelta(seconds=1)).astimezone(tz)
            with self.assertRaises(ValueError):
                mail_guard.run(cmd)
            clock.now.side_effect = evening.astimezone
            self.assertTrue(mail_guard.run(cmd)["send_once"])
            self.assertFalse(mail_guard.run(cmd)["send_once"])
            midnight = evening + timedelta(hours=4)
            clock.now.side_effect = midnight.astimezone
            with self.assertRaises(ValueError):
                mail_guard.run(cmd)
        self.assertTrue(self.cli(*self.claim)["send_once"])
        self.assertEqual({n["kind"] for n in self.cli("status")["notices"]}, {"daily", "event"})

    def test_private_path_only(self):
        self.cli("init", "--confirmed-new", prefix=["--home", self.home.name, *self.args[2:]], ok=False)
        self.init()
        if hasattr(os, "getuid"):
            self.home.chmod(0o755)
            self.cli(*self.claim, ok=False)
            self.home.chmod(0o700)
            self.db.chmod(0o644)
            self.cli(*self.claim, ok=False)
            self.db.chmod(0o600)
        target = self.db.rename(self.root / "db")
        try:
            self.db.symlink_to(target)
        except OSError:
            self.skipTest("目录不支持链接")
        self.cli(*self.claim, ok=False)


if __name__ == "__main__":
    unittest.main()
