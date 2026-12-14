"""Check the handoff boundary using the actual source tree and a temporary store."""

import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "wenlv-h5-contests/scripts"
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path):
    import delivery
    import ledger
    import production


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.asset = SCRIPTS / "delivery.py"

    def test_key_normalization(self):
        self.assertEqual(delivery.event_key("　Ｄｏｔｓ  ＣＯＤＥＸ　"), "dotscodex")

    def test_export_never_creates_missing_queue(self):
        for root in (self.home, self.home / "private"):
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "未初始化"):
                delivery.export(root, self.asset.stem, production.digest(self.asset.read_bytes()))
        self.assertFalse(any(self.home.iterdir()))

    def test_missing_order_cannot_export(self):
        production.run(["--root", str(self.home), "init", "--confirmed-new"])
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opened, \
                self.assertRaisesRegex(ValueError, "未找到工单"):
            delivery.export(self.home, self.asset.stem, production.digest(self.asset.read_bytes()))
        self.assertTrue(opened.call_args.args[0].endswith("?mode=ro"))
        self.assertEqual(production.run(["--root", str(self.home), "list"])["orders"], [])

    def test_ledger_snapshot_matches_production(self):
        stored = ledger.snapshot(self.home, self.asset)
        saved = Path(stored["path"])
        self.assertTrue(saved.is_relative_to(self.home / "ledger-files"))
        self.assertEqual(saved.read_bytes(), self.asset.read_bytes())
        self.assertEqual(stored["sha256"], hashlib.sha256(self.asset.read_bytes()).hexdigest())
        self.assertEqual(production.snapshot(saved.parent)[self.asset.name],
                         {k: stored[k] for k in ("sha256", "bytes")})

    def test_modified_snapshot_fails_before_review(self):
        stored = ledger.snapshot(self.home, self.asset)
        saved = Path(stored["path"])
        saved.chmod(0o600)
        saved.write_bytes(saved.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "材料已变动"):
            ledger.verify(self.home, {"files": [stored], "review": stored})

    def test_ledger_rejects_outside_files(self):
        stored = ledger.snapshot(self.home, self.asset)
        other = dict(stored, path=str(self.asset))
        with self.assertRaisesRegex(ValueError, "材料越界"):
            ledger.verify(self.home, {"files": [other], "review": stored})

    @unittest.skipIf(os.name == "nt", "Link creation may require additional privileges")
    def test_ledger_rejects_symlink(self):
        link = self.home / self.asset.name
        link.symlink_to(self.asset)
        with self.assertRaises(ValueError):
            ledger.snapshot(self.home, link)

    def test_channel_restrictions(self):
        public_url = "https://docs.python.org/3/library/hashlib.html"
        self.assertEqual(ledger.target(SimpleNamespace(channel="web", target=public_url)), public_url)
        for channel, invalid in (("web", public_url.replace("https:", "http:")),
                                 ("web", self.asset.as_uri()), ("email", public_url)):
            with self.subTest(channel=channel, target=invalid), self.assertRaises(ValueError):
                ledger.target(SimpleNamespace(channel=channel, target=invalid))


if __name__ == "__main__":
    unittest.main()
