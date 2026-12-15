"""Use the repository's own files for isolated queue and integrity checks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "wenlv-h5-contests/scripts"
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path):
    import production

SCRIPT = SCRIPTS / "production.py"


class ProductionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "private"
        self.work = self.base / "work"
        self.work.mkdir()
        self.asset = self.work / SCRIPT.name
        shutil.copyfile(SCRIPT, self.asset)
        # This request describes the actual source-copy check performed here.
        self.job = SCRIPT.stem
        self.request_data = {
            "event_key": SCRIPT.name,
            "rules_url": "https://docs.python.org/3/library/hashlib.html",
            "requirements": "核对源文件与临时副本的 SHA-256",
            "deadline": "临时目录清理前",
            "deliverables": [SCRIPT.name],
        }

    def go(self, *args):
        return production.run(["--root", str(self.root), *args])

    def initialize(self):
        return self.go("init", "--confirmed-new")

    @property
    def db(self):
        return self.root / "production.sqlite3"

    def request(self):
        data = self.base / "request.json"
        data.write_text(json.dumps(self.request_data), encoding="utf-8")
        return self.go("request", self.job, str(data))

    def deliver_source_copy(self):
        self.request()
        token = self.go("claim", self.job)["token"]
        proof = self.base / (self.job + "-evidence")
        proof.mkdir()
        result = subprocess.run([sys.executable, "-I", "-B", str(self.asset), "--root",
                                 str(self.root), "probe"], capture_output=True, check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), self.go("probe"))
        self.assertEqual(self.asset.read_bytes(), SCRIPT.read_bytes())
        observed = proof / "probe.json"
        observed.write_bytes(result.stdout)
        report = self.base / "audit.json"
        report.write_bytes(production.encoded(dict(
            scores=production.LIMITS, basis=dict.fromkeys(production.LIMITS, observed.name),
            reviewer=self.id(), review_mode="self", blockers=[], fixes=[],
            playthrough=dict(environment=sys.version, path="production.py probe", complete=True,
                             artifact=SCRIPT.name, sha256=hashlib.sha256(self.asset.read_bytes()).hexdigest(),
                             evidence=observed.name))))
        self.go("review", self.job, token, str(report), str(self.work), str(proof))
        return self.go("deliver", self.job, token)

    def test_recover_accepted_handoff_read_only_after_restart(self):
        self.initialize()
        self.request_data["threshold"] = 93
        delivery = self.deliver_source_copy()
        self.assertEqual([], self.go("handoff")["handoffs"])
        with self.assertRaisesRegex(ValueError, "验收记录"):
            self.go("handoff", self.job)
        pin = delivery["delivery_sha256"]
        record = self.go("accept", self.job, pin)["handoff"]
        self.assertEqual("check_mandate", record["next"])
        self.assertEqual(record, self.go("accept", self.job, pin)["handoff"])
        self.assertEqual(1, self.go("probe")["accepted_count"])
        self.assertEqual(record["production_status"], "accepted")
        self.assertEqual(record["acceptance_status"], "accepted")
        self.assertEqual(record["event_key"], self.request_data["event_key"])
        self.assertEqual(record["order"], self.job)
        self.assertEqual(record["accepted_at"], self.go("status", self.job)["accepted_at"])
        self.assertEqual(record["threshold"], 93)
        self.assertEqual(record["version"], 1)
        self.assertEqual(record["production_score"], delivery["manifest"]["total"])
        self.assertEqual(record["delivery_sha256"], pin)
        before = self.db.read_bytes(), self.db.stat().st_mtime_ns
        # Losing the command response must not lose an accepted version.
        proc = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--root", str(self.root),
                               "handoff"], capture_output=True, check=True, timeout=30)
        self.assertEqual([record], json.loads(proc.stdout)["handoffs"])
        for scope, action in (("production", "deliver_to_owner"), ("single", "reconcile_submission"),
                              ("continuous", "reconcile_continuous")):
            state = self.go("handoff", self.job, "--scope", scope)
            self.assertEqual([dict(record, scope=scope, next=action)], state["handoffs"])
            self.assertFalse(state["grants_outbound"] or state["grants_schedule"])
            self.assertFalse(record["grants_outbound"] or record["grants_schedule"])
        with self.assertRaisesRegex(ValueError, "单场"):
            self.go("handoff", "--scope", "single")
        self.assertEqual(before, (self.db.read_bytes(), self.db.stat().st_mtime_ns))
        self.go("stop")
        paused = self.go("handoff", "--scope", "continuous")
        self.assertTrue(paused["stopped"])
        self.assertEqual("stopped", paused["handoffs"][0]["next"])
        self.assertTrue(self.go("probe")["stopped"])

    def test_damaged_accepted_file_blocks_only_its_original_order(self):
        self.initialize()
        first = self.job
        delivery = self.deliver_source_copy()
        self.go("accept", self.job, delivery["delivery_sha256"])
        self.job += "-second"
        self.request_data["event_key"] = self.job
        second = self.deliver_source_copy()
        self.go("accept", self.job, second["delivery_sha256"])
        path = Path(delivery["directory"]) / "files" / SCRIPT.name
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "实物已变"):
            self.go("handoff", first)
        state = self.go("handoff", "--scope", "continuous")
        self.assertEqual([first], [e["order"] for e in state["blocked"]])
        self.assertEqual([self.job], [e["order"] for e in state["handoffs"]])
        self.assertEqual(2, self.go("probe")["accepted_count"])

    def test_snapshot_copies_exact_bytes(self):
        dest = self.base / "copy"
        raw = SCRIPT.read_bytes()
        files = production.snapshot(self.work, dest)
        self.assertEqual(files, {SCRIPT.name: {
            "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}})
        self.assertEqual(files, production.snapshot(dest))
        self.assertEqual((dest / SCRIPT.name).read_bytes(), raw)

    def test_changed_file_cannot_overwrite_snapshot(self):
        dest = self.base / "copy"
        files = production.snapshot(self.work, dest)
        self.asset.write_bytes(self.asset.read_bytes() + b"\n")
        self.assertNotEqual(files, production.snapshot(self.work))
        with self.assertRaises(FileExistsError):
            production.snapshot(self.work, dest)
        self.assertEqual(files, production.snapshot(dest))

    def test_rejects_empty_files_and_empty_folders(self):
        self.asset.write_bytes(b"")
        with self.assertRaises(ValueError):
            production.snapshot(self.work)
        self.asset.unlink()
        with self.assertRaises(ValueError):
            production.snapshot(self.work)

    @unittest.skipIf(os.name == "nt", "Link creation may require additional privileges")
    def test_rejects_links(self):
        self.asset.unlink()
        self.asset.symlink_to(SCRIPT)
        with self.assertRaises(ValueError):
            production.snapshot(self.work)
        self.asset.unlink()
        shutil.copyfile(SCRIPT, self.asset)
        os.link(self.asset, self.base / "other")
        with self.assertRaises(ValueError):
            production.snapshot(self.work)

    def test_threshold_boundaries(self):
        self.initialize()
        self.request()
        self.assertEqual(85, self.go("status", self.job)["request"]["threshold"])
        for n in (84, 101, 85.0, True):
            with self.subTest(n=n), self.assertRaises(ValueError):
                production.validate_request(dict(self.request_data, threshold=n))
        for n in (85, 100):
            production.validate_request(dict(self.request_data, threshold=n))

    def test_score_limits_require_all_five_integer_components(self):
        self.assertEqual(production.LIMITS, dict(visual=25, interaction=25, culture=20,
                                                 stability=20, delivery=10))
        for key, cap in production.LIMITS.items():
            for bad in (True, cap + 1, -1):
                audit = {"scores": {**production.LIMITS, key: bad},
                         "basis": dict.fromkeys(production.LIMITS, SCRIPT.name)}
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                    production.score({}, audit, {}, {})

    def test_rejects_unsafe_or_duplicate_names(self):
        for names in (["../file"], [".git/config"], ["/file"], ["a//b"], ["a", "A"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                production.validate_request(dict(self.request_data, deliverables=names))

    def test_idempotent_request_and_duplicate_event(self):
        self.initialize()
        first = self.request()
        self.assertTrue(self.request()["existing"])
        self.request_data["threshold"] = 92
        with self.assertRaises(ValueError):
            self.request()
        self.job += "-copy"
        with self.assertRaises(ValueError):
            self.request()
        self.assertEqual([row["id"] for row in self.go("list")["orders"]], [first["id"]])

    def test_concurrent_claim_and_expiry(self):
        self.initialize()
        self.request()

        def claim_one(_):
            try:
                return self.go("claim", self.job)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            winners = [x for x in pool.map(claim_one, range(6)) if x]
        self.assertEqual(len(winners), 1)
        lease = winners[0]
        with patch.object(production.time, "time", return_value=lease["lease_until"] + 1):
            with self.assertRaises(ValueError):
                self.go("renew", self.job, lease["token"])
            self.assertNotEqual(self.go("claim", self.job)["token"], lease["token"])

    def test_stop_invalidates_lease(self):
        self.initialize()
        self.request()
        token = self.go("claim", self.job)["token"]
        self.go("renew", self.job, token)
        self.go("stop")
        self.assertTrue(self.go("list")["stopped"])
        with self.assertRaises(ValueError):
            self.go("claim", self.job)
        with self.assertRaises(ValueError):
            self.go("resume")
        self.go("resume", "--confirmed")
        with self.assertRaises(ValueError):
            self.go("renew", self.job, token)
        self.assertNotEqual(token, self.go("claim", self.job)["token"])

    def test_cannot_deliver_unreviewed_source(self):
        self.initialize()
        self.request()
        token = self.go("claim", self.job)["token"]
        with self.assertRaisesRegex(ValueError, "未达标"):
            self.go("deliver", self.job, token)
        self.assertEqual(0, self.go("status", self.job)["version"])

    @unittest.skipUnless(hasattr(os, "getuid"), "Requires POSIX permissions")
    def test_private_directory_mode(self):
        self.root.mkdir()
        self.root.chmod(0o755)
        for args in (("init", "--confirmed-new"), ("probe",), ("list",), ("stop",)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "0700"):
                self.go(*args)
        self.assertFalse(any(self.root.iterdir()))

    def test_probe_and_all_other_commands_never_create_missing_queue(self):
        job, path = self.job, str(self.asset)
        commands = [
            ("list",), ("handoff",), ("status", job), ("request", job, path), ("claim", job),
            ("renew", job, job), ("review", job, job, path, path, path),
            ("deliver", job, job), ("verify", job), ("accept", job, job),
            ("return", job, job, job), ("stop",), ("resume", "--confirmed"),
        ]
        for reason in ("directory_missing", "database_missing"):
            if reason == "database_missing":
                self.root.mkdir(mode=0o700)
            state = self.go("probe")
            self.assertFalse(state["initialized"])
            self.assertEqual(state["reason"], reason)
            self.assertIsNone(state["in_flight"])
            self.assertIsNone(state["stopped"])
            for args in commands:
                with self.subTest(reason=reason, args=args), self.assertRaisesRegex(ValueError, "未初始化"):
                    self.go(*args)
            if reason == "directory_missing":
                self.assertFalse(self.root.exists())
            else:
                self.assertFalse(any(self.root.iterdir()))

    def test_init_requires_explicit_confirmation_and_an_empty_directory(self):
        with self.assertRaisesRegex(ValueError, "--confirmed-new"):
            self.go("init")
        self.assertFalse(self.root.exists())
        self.root.mkdir(mode=0o700)
        for name in (".production-init", ".DS_Store", self.job, self.db.name,
                     self.db.name+"-wal", self.db.name+"-shm", self.db.name+"-journal"):
            with self.subTest(name=name):
                entry = self.root / name
                if name == self.job:
                    entry.mkdir()
                else:
                    entry.write_bytes(b"")
                with self.assertRaisesRegex(ValueError, "非空"):
                    self.initialize()
                self.assertEqual([entry], list(self.root.iterdir()))
                if entry.is_dir():
                    entry.rmdir()
                else:
                    entry.unlink()
        state = self.initialize()
        self.assertEqual(self.go("probe"), state)
        self.assertTrue(state["initialized"])
        self.assertFalse(state["stopped"])
        self.assertFalse(state["in_flight"])
        self.assertEqual(0, state["order_count"])
        self.assertEqual([self.db], list(self.root.iterdir()))

    def test_init_race_has_a_single_winner(self):
        def once(_):
            try:
                return self.initialize()
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = [x for x in pool.map(once, range(6)) if x]
        self.assertEqual([self.go("probe")], results)
        self.assertEqual(1, self.db.stat().st_nlink)
        self.assertEqual([self.db], list(self.root.iterdir()))

    def test_init_cannot_reset_stopped_queue_or_pending_orders(self):
        original = self.initialize()
        self.request()
        self.go("stop")
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "非空"):
            self.initialize()
        self.assertEqual(self.go("probe"), dict(original, stopped=True, order_count=1, in_flight=True))
        self.assertTrue(self.go("list")["stopped"])
        self.assertTrue(self.go("status", self.job)["stopped"])
        self.assertEqual(before, self.db.read_bytes())

    def test_sqlite_error_cannot_publish_partial_database(self):
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("I/O")):
            with self.assertRaises(sqlite3.OperationalError):
                self.initialize()
        self.assertFalse(any(self.root.iterdir()))
        self.assertEqual("database_missing", self.go("probe")["reason"])

    def test_reads_use_read_only_uris_and_never_take_writer_lock(self):
        self.root = self.base / ("制作 # %" if os.name == "nt" else "制作 ?mode=rwc # %")
        self.initialize()
        self.request()
        before = self.db.read_bytes(), self.db.stat().st_mtime_ns
        connect = sqlite3.connect
        with closing(connect(self.db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch.object(sqlite3, "connect", wraps=connect) as opened:
                self.assertTrue(self.go("probe")["in_flight"])
                self.assertFalse(self.go("list")["stopped"])
                self.assertEqual([], self.go("handoff")["handoffs"])
                self.assertEqual(self.job, self.go("status", self.job)["id"])
                with self.assertRaisesRegex(ValueError, "没有已交付"):
                    self.go("verify", self.job)
                self.assertEqual(5, opened.call_count)
                for call in opened.call_args_list:
                    self.assertEqual(self.db.as_uri()+"?mode=ro", call.args[0])
                    self.assertTrue(call.kwargs["uri"])
        self.assertEqual(before, (self.db.read_bytes(), self.db.stat().st_mtime_ns))
        self.assertEqual([self.db], list(self.root.iterdir()))

    def test_database_removed_during_open_is_not_recreated(self):
        connect = sqlite3.connect
        def remove_then_open(filename, **kwargs):
            self.db.unlink()
            return connect(filename, **kwargs)

        for action in ("list", "stop"):
            with self.subTest(action=action):
                self.initialize()
                with patch.object(sqlite3, "connect", side_effect=remove_then_open):
                    with self.assertRaises((sqlite3.Error, PermissionError)):
                        self.go(action)
                if os.name == "nt" and self.db.exists():
                    self.db.unlink()
                self.assertFalse(any(self.root.iterdir()))

    def test_incomplete_schema_and_lost_stop_record_cannot_be_repaired_implicitly(self):
        for sql in ("DELETE FROM control", "UPDATE control SET stopped=2", "DROP TABLE versions"):
            self.initialize()
            with closing(sqlite3.connect(self.db)) as cx:
                cx.execute(sql)
                cx.commit()
            before = self.db.read_bytes()
            for args in (("probe",), ("list",), ("stop",), ("resume", "--confirmed")):
                with self.subTest(sql=sql,args=args), self.assertRaises(ValueError):
                    self.go(*args)
                self.assertEqual(before, self.db.read_bytes())
            self.db.unlink()

    def test_unresolved_journal_or_wal_is_not_opened(self):
        self.initialize()
        for suffix in ("-journal", "-shm", "-wal"):
            sidecar = self.db.with_name(self.db.name + suffix)
            sidecar.touch()
            for action in ("list", "probe", "stop"):
                with self.subTest(suffix=suffix,action=action), self.assertRaisesRegex(ValueError, "日志"):
                    self.go(action)
            self.assertTrue(sidecar.is_file())
            sidecar.unlink()
        with closing(sqlite3.connect(self.db)) as cx:
            self.assertEqual(cx.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        with self.assertRaisesRegex(ValueError, "WAL"):
            self.go("list")
        self.assertEqual([self.db], list(self.root.iterdir()))

    @unittest.skipIf(os.name == "nt", "Link creation may require additional privileges")
    def test_rejects_linked_root_or_database(self):
        loop = self.base / "loop"
        loop.symlink_to(loop, target_is_directory=True)
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--root", str(loop / "private"),
                                 "init", "--confirmed-new"], capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error", json.loads(result.stderr))
        self.root.symlink_to(self.work, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.initialize()
        self.root.unlink()
        self.initialize()
        saved = self.db.rename(self.base / self.db.name)
        self.db.symlink_to(saved)
        with self.assertRaises(ValueError):
            self.go("list")
        self.db.unlink()
        os.link(saved, self.db)
        with self.assertRaises(ValueError):
            self.go("stop")

    def test_cli_env(self):
        env = dict(os.environ, WENLV_PRODUCTION_ROOT=str(self.root))
        for args in (("list",), ("init",), ("init", "--confirmed")):
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), *args], env=env,
                                    capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.root.exists())
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "init", "--confirmed-new"], env=env,
                                capture_output=True, check=True, timeout=30)
        self.assertTrue(json.loads(result.stdout)["initialized"])
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "list"], env=env,
                                capture_output=True, check=True, timeout=30)
        self.assertEqual({"stopped": False, "orders": []}, json.loads(result.stdout))
        self.assertTrue((self.root / "production.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
