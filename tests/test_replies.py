"""Offline CLI contracts. Every binding belongs to a temporary test directory."""
import hashlib
import json
from pathlib import Path
from contextlib import closing
import secrets
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
import tempfile
import time
import unittest
import uuid


SCRIPT = Path(__file__).resolve().parents[1] / "wenlv-h5-contests" / "scripts" / "replies.py"


def digest():
    return hashlib.sha256(secrets.token_bytes(32)).hexdigest()


class ReplyChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.account = hashlib.sha256(self.home.as_uri().encode()).hexdigest()
        self.owner = str(uuid.uuid5(uuid.NAMESPACE_URL, self.home.as_uri()))
        self.bind()

    def bind(self):
        binding = self.home / "binding.json"
        binding.write_text(json.dumps(dict(account_sha256=self.account, owner_id=self.owner)), encoding="utf-8")
        binding.chmod(0o600)

    def command(self, *argv, data=None, ok=True, account=None):
        args = [sys.executable, "-X", "utf8", "-B", str(SCRIPT), "--home", str(self.home),
                "--account-sha256", account or self.account, *argv]
        raw = subprocess.run(args, input=json.dumps(data), encoding="utf-8", capture_output=True, timeout=45)
        if ok is None:
            return raw
        self.assertEqual(raw.returncode == 0, ok, raw.stderr)
        return json.loads(raw.stdout) if ok else raw.stderr

    def start(self, scope="contest"):
        self.base = self.command("start", "--scope", scope, "--running-confirmed")
        self.assertTrue(self.base["initialized"])
        self.assertEqual(self.base["scope"], scope)
        self.assertEqual(self.base["outstanding"], [])

    def item(self, kind="reply", basis="contest_ref", incoming=True):
        return dict(id_sha256=digest(), received=self.base["cursor"], kind=kind,
                    basis=basis, incoming=incoming)

    def scan(self, *items, ok=True, **changes):
        b = dict(cursor=self.base["cursor"], query_from=self.base["query_from"],
                 through=int(time.time()), complete=True, items=list(items))
        return self.command("scan", "--running-confirmed", data=dict(b, **changes), ok=ok)

    def reserve(self, *items, ok=True):
        return self.command("reserve", "--running-confirmed", ok=ok,
                            data=dict(ids=[r["id_sha256"] for r in items]))

    def test_start_baseline_no_old_notifications(self):
        self.assertFalse(self.command("status")["initialized"])
        self.start()
        self.assertGreaterEqual(self.base["cursor"], int(time.time()) - 10)
        item = self.item()
        item["received"] -= 60
        self.scan(item, ok=False)
        self.assertEqual(self.command("start", "--running-confirmed"), self.base)
        self.command("start", "--running-confirmed", "--scope", "all", ok=False)

    def test_contest_scope(self):
        self.start()
        positives = [self.item("bounce"), self.item("reply", "contest_thread"),
                     self.item("supplement", "organizer_event"), self.item("award")]
        ignored = [self.item("reply", "personal_thread"), self.item("other"),
                   self.item("bounce", "contest_thread"), self.item(incoming=False),
                   self.item("reply", "none"), self.item("other", "none")]
        result = self.scan(*(positives + ignored + positives))
        self.assertEqual({p["id_sha256"] for p in positives},
                         {p["id_sha256"] for p in result["outstanding"]})

    def test_all_scope(self):
        self.start("all")
        keep = self.item("reply", "personal_ref")
        result = self.scan(keep, self.item("reply", "none"), self.item("other"),
                           self.item("receipt", "personal_thread"), self.item("bounce"))
        self.assertEqual(len(result["outstanding"]), 2)
        self.assertIn(keep["id_sha256"], {p["id_sha256"] for p in result["outstanding"]})

    def test_no_partial_or_stale_cursor(self):
        self.start()
        item = self.item()
        self.scan(item, complete=False, ok=False)
        self.scan(item, cursor=self.base["cursor"] - 1, ok=False)
        self.scan(item, through=int(time.time()) + 999, ok=False)
        self.scan(item, query_from=0, ok=False)
        self.scan(item, dict(self.item(), received=0), ok=False)
        self.assertEqual(self.command("status"), self.base)

    def test_delayed_arrival_handled_after_overlap(self):
        self.start()
        # Advance the read cursor in the isolated store without touching a real mailbox.
        until = self.base["cursor"]
        with closing(sqlite3.connect(str(self.home / "replies.sqlite3"))) as db, db:
            db.execute("UPDATE settings SET opened=?", (until - 100000,))
        self.base = self.command("status")
        self.assertEqual(self.base["query_from"], until - 86400)
        item = self.item()
        item["received"] -= 86400
        # Keep the first scan at the inclusive boundary even if the CLI crosses a second.
        self.scan(dict(item, received=item["received"] - 1), through=until, ok=False)
        self.assertEqual(len(self.scan(item, through=until)["outstanding"]), 1)
        self.base = self.command("status")
        self.assertEqual(self.base["query_from"], item["received"])
        self.assertEqual(len(self.scan(item)["outstanding"]), 1)

    def test_payload_minimization(self):
        self.start()
        marker = secrets.token_hex(10)
        for field in ("body", "subject", "address", "id_sha256"):
            error = self.scan(dict(self.item(), **{field: marker}), ok=False)
            self.assertNotIn(marker, error)
        self.assertNotIn(marker.encode(), (self.home / "replies.sqlite3").read_bytes())

    def test_unknown_no_reissue_after_interruption(self):
        self.start()
        first, second = self.item(), self.item()
        self.scan(first, second)
        ticket = self.reserve(first)["ticket"]
        self.reserve(second, first, ok=False)
        self.reserve(first, ok=False)
        state = self.command("status")["outstanding"]
        self.assertEqual([r["ticket"] for r in state if r["state"] == "unknown"], [ticket])
        self.assertEqual([r["id_sha256"] for r in state if r["state"] == "pending"], [second["id_sha256"]])

    def test_sent_immutable_and_no_repeat(self):
        self.start()
        first, second = self.item(), self.item()
        self.scan(first, second)
        ticket = self.reserve(first, second)["ticket"]
        data = dict(ticket=ticket, outcome="sent", evidence_sha256=digest())
        for _ in range(2):
            self.assertEqual(self.command("resolve", data=data)["state"], "sent")
        self.command("resolve", data=dict(data, outcome="not_sent"), ok=False)
        self.reserve(first, second, ok=False)
        self.base = self.command("status")
        self.assertEqual(self.base["sent_count"], 2)
        self.assertEqual(self.scan(first, second)["outstanding"], [])

    def test_proven_unsent_required_for_another_attempt(self):
        self.start()
        entry = self.item()
        self.scan(entry)
        ticket = self.reserve(entry)["ticket"]
        data = dict(ticket=ticket, outcome="not_sent", evidence_sha256=digest())
        self.command("resolve", data=dict(data, evidence_sha256=None), ok=False)
        self.reserve(entry, ok=False)
        self.command("resolve", data=data)
        self.assertNotEqual(self.reserve(entry)["ticket"], ticket)

    def test_concurrent_reservation(self):
        self.start()
        entry = self.item()
        self.scan(entry)
        with ThreadPoolExecutor(max_workers=6) as pool:
            winners = list(pool.map(lambda _: self.reserve(entry, ok=None).returncode == 0, range(6)))
        self.assertEqual(sum(winners), 1)

    def test_stop_and_ledger(self):
        self.command("start", ok=False)
        self.start()
        entry = self.item()
        self.scan(entry)
        self.command("stop")
        self.reserve(entry, ok=False)
        self.command("start", "--running-confirmed", ok=False)
        self.assertTrue(self.command("status")["stopped"])
        ledger = self.home / "ledger.sqlite3"
        with closing(sqlite3.connect(str(ledger))) as db, db:
            ledger.chmod(0o600)
            db.execute("CREATE TABLE binding(owner TEXT, account TEXT, stopped INTEGER)")
            db.execute("INSERT INTO binding VALUES(?,?,1)", (self.owner, self.account))
        self.command("resume", "--running-confirmed", ok=False)
        self.assertTrue(self.command("status")["ledger_stopped"])
        with closing(sqlite3.connect(str(ledger))) as db, db:
            db.execute("UPDATE binding SET stopped=0")
        self.command("resume", "--running-confirmed")
        with closing(sqlite3.connect(str(ledger))) as db, db:
            db.execute("UPDATE binding SET stopped=1")
        self.reserve(entry, ok=False)
        self.scan(entry, ok=False)
        self.assertTrue(self.command("stop")["stopped"])

    def test_account_ownership_and_binding(self):
        self.start()
        self.command("status", account=digest(), ok=False)
        self.owner = str(uuid.uuid5(uuid.NAMESPACE_URL, SCRIPT.as_uri()))
        self.bind()
        self.command("status", ok=False)


if __name__ == "__main__":
    unittest.main()
