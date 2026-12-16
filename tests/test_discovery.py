"""Isolated checks for search planning, qualification and read-only reporting."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "wenlv-h5-contests" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path):
    import discovery as search


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.log, self.delta = self.root / "log.json", self.root / "run.json"
        self.day = (datetime.now(search.BEIJING) - timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        self.tick = timedelta(seconds=1)
        self.url = "https://docs.python.org/3/library/datetime.html"
        self.query = dict(query="query", scope="scope", sources=[self.url])
        self.fields = {field: field for field in ("key", "contest", "track", "reason")}
        self.pending = dict(self.fields, source=self.url, status="待核",
                            recheck_at=(self.day + self.tick).isoformat())
        self.passed = dict(self.fields, source=self.url, status="初筛通过", form="互动应用",
                           delivery="delivery", cash=1, currency="CNY", registration="随作品",
                           deadline=self.day.date().isoformat())

    def batch(self, *rows, at=None):
        return dict(at=(at or self.day).isoformat(), queries=[self.query], candidates=list(rows))

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / "discovery.py"), *args],
                                cwd=self.root, capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertNotIn(str(self.root), result.stderr)
        if ok:
            return result.stdout if "--text" in args else json.loads(result.stdout)
        self.assertFalse(result.stdout)

    def test_plan_rotates_across_beijing_noon(self):
        am = self.day + timedelta(hours=11, minutes=59)
        pm = am + timedelta(minutes=1)
        self.assertEqual(search.plan(pm), search.plan(pm.astimezone(timezone.utc)))
        for field, pool in (("region", search.REGIONS), ("channel", search.CHANNELS)):
            self.assertNotEqual(search.plan(am)[field], search.plan(pm)[field])
            self.assertEqual({search.plan(self.day + timedelta(hours=12 * i))[field]
                              for i in range(len(pool))}, set(pool))

    def test_plan_keeps_broad_pass_separate_and_never_records_a_run(self):
        plan = self.cli("plan")
        words = plan["suggested_queries"]
        broad = [q for q in words if not any(s in q for s in ("H5", "小游戏", "奖金", "现金"))]
        self.assertTrue(any("创作者" in q for q in broad))
        self.assertTrue(any("应用" in q for q in broad))
        self.assertTrue(any("H5" in q for q in words))
        self.assertFalse(list(self.root.iterdir()))

    def test_interactive_application_requires_all_evidence(self):
        for form in ("互动应用", "小程序", "互动网页", "H5"):
            row = dict(self.passed, form=form)
            self.assertEqual(search.validate_run(self.batch(row)), self.day)
        for field in search.PROOF:
            row = self.passed.copy()
            del row[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                search.validate_run(self.batch(row))
        for patch_row in (dict(form="应用类"), dict(form="视频"), dict(cash=True), dict(cash=0),
                          dict(cash=float("inf")), dict(currency=""), dict(delivery=" ")):
            with self.subTest(change=patch_row), self.assertRaises(ValueError):
                search.validate_run(self.batch(dict(self.passed, **patch_row)))

    def test_deadline_is_inclusive_in_beijing(self):
        end = self.day + timedelta(days=1) - self.tick
        self.assertTrue(search.valid_window(self.passed, end))
        self.assertFalse(search.valid_window(self.passed, end + self.tick))
        utc = self.day.astimezone(timezone.utc).isoformat()
        for field in ("deadline", "registration"):
            row = dict(self.passed, **{field: utc})
            self.assertTrue(search.valid_window(row, self.day))
            with self.assertRaises(ValueError):
                search.validate_run(self.batch(row, at=self.day + self.tick))
        search.validate_run(self.batch(dict(self.passed, registration="已报名")))
        with self.assertRaises(ValueError):
            search.validate_run(self.batch(dict(self.passed, deadline=self.day.replace(tzinfo=None).isoformat())))

    def test_pending_requires_future_check_and_linked_source(self):
        for state in ("待核", "未开放"):
            row = dict(self.pending, status=state)
            log = search.append(None, self.batch(row))
            self.assertEqual(search.summary(log, self.day)["due"], [])
            self.assertEqual(search.summary(log, self.day + self.tick)["due"], [row])
            with self.assertRaises(ValueError):
                search.validate_run(self.batch(row, at=self.day + self.tick))
            del row["recheck_at"]
            with self.assertRaises(ValueError):
                search.validate_run(self.batch(row))
        with self.assertRaises(ValueError):
            search.validate_run(self.batch(dict(self.pending, source=self.url + "/")))

    def test_incomplete_queries_and_nonpublic_sources(self):
        for value in ("", "file:///etc", "https://localhost/", "https://user:@host.invalid/",
                      "https://127.0.0.1/", "https://host.local/", self.url + "?access_token=",
                      self.url + "?%74oken=1", self.url + "?%2574oken=1",
                      self.url + "?id=1&SESSION_ID=", self.url + "#code="):
            with self.subTest(value=value), self.assertRaises(ValueError):
                search.validate_run(dict(self.batch(), queries=[dict(self.query, sources=[value])]))
        for queries in ([], [dict(self.query, scope="")], [dict(self.query, query="a\nb")],
                        [dict(self.query, account="")], [dict(self.query, error=" ")],
                        [dict(self.query, error="Authorization:")], [dict(self.query, query="secret=")]):
            with self.assertRaises(ValueError):
                search.validate_run(dict(self.batch(), queries=queries))
        with self.assertRaises(ValueError):
            search.validate_run(self.batch(dict(self.pending, recipient="")))
        with self.assertRaises(ValueError):
            search.validate_run(self.batch(dict(self.pending, reason="cookie:")))

    def test_no_records_and_failed_queries_are_not_zero_results(self):
        empty = dict(self.batch(), queries=[dict(self.query, sources=[])])
        error = dict(empty, queries=[dict(empty["queries"][0], error="error")])
        for batch, at, expected in ((empty, self.day, "未发现新增候选"),
                                    (error, self.day, "error"),
                                    (empty, self.day + timedelta(days=1), "缺少检索记录")):
            report = search.summary(search.append(None, batch), at)
            message = search.render(report)
            self.assertIn(expected, message)
            if report["errors"] or not report["runs"]:
                self.assertNotIn("未发现新增候选", message)

    def test_transition_updates_state_without_counting_a_second_candidate(self):
        first = self.batch(self.pending, at=self.day - self.tick)
        log = search.append(None, first)
        log = search.append(log, self.batch(self.passed))
        report = search.summary(log, self.day)
        self.assertEqual((report["runs"], report["queries"]), (1, 1))
        self.assertEqual(report["qualified"], [self.passed])
        self.assertEqual(report["pending"] + report["added"], [])
        self.assertEqual(search.summary(log, self.day, first["at"])["added"], [self.passed])
        self.assertEqual(search.append(log, first), log)
        self.assertFalse(search.summary(log, self.day + self.tick,
                                        (self.day + self.tick).isoformat())["qualified"])
        row = dict(self.fields, source=self.url, status="未入选")
        log = search.append(log, self.batch(row, at=self.day + self.tick))
        report = search.summary(log, self.day + self.tick)
        self.assertFalse(report["qualified"])
        self.assertEqual(report["excluded"], [row])
        self.assertIn(row["reason"], search.render(report))

    def test_expiry_does_not_change_original(self):
        log = search.append(None, self.batch(self.passed))
        tomorrow = self.day + timedelta(days=1)
        report = search.summary(log, tomorrow)
        self.assertFalse(report["qualified"])
        self.assertEqual(report["excluded"][0]["key"], self.passed["key"])
        self.assertFalse(search.summary(log, tomorrow + timedelta(days=1))["excluded"])
        self.assertEqual(log["runs"][0]["candidates"][0]["status"], "初筛通过")

    def test_replay_still_validates_later_rounds(self):
        first = self.batch()
        for invalid in (first, self.batch(at=self.day - self.tick), {}, dict(first, queries=[])):
            with self.assertRaises(ValueError):
                search.append(dict(runs=[first, invalid]), first)

    def test_identity_order_and_replay_checks(self):
        log = search.append(None, self.batch(self.pending))
        for batch in (self.batch(self.pending, self.pending), self.batch(self.passed),
                      self.batch(at=self.day - self.tick),
                      self.batch(at=datetime.now(search.BEIJING) + timedelta(days=1)),
                      self.batch(dict(self.passed, track="key"), at=self.day + self.tick),
                      self.batch(dict(self.passed, contest="key"), at=self.day + self.tick)):
            with self.assertRaises(ValueError):
                search.append(log, batch)
        with self.assertRaises(ValueError):
            search.summary(log, self.day - self.tick)
        with self.assertRaises(ValueError):
            search.summary(log, self.day, (self.day + self.tick).isoformat())

    def test_cli_preserves_original_on_conflict_and_locked_or_invalid_input(self):
        self.delta.write_text(json.dumps(self.batch()))
        command = ("record", self.log, self.delta)
        self.cli(*command, ok=False)
        self.cli("summary", self.log, ok=False)
        self.assertFalse(self.log.exists())
        self.cli(*command, "--confirmed-new")
        before = self.log.read_bytes()
        if hasattr(os, "getuid"):
            self.assertFalse(self.log.stat().st_mode & 0o077)
        self.cli(*command, "--confirmed-new", ok=False)
        self.cli(*command)
        self.cli("summary", self.log, "--text")
        lock = self.root / ("." + self.log.name + ".lock")
        lock.mkdir()
        self.cli(*command, ok=False)
        lock.rmdir()
        self.delta.write_text('{"at":null,"at":null}')
        self.cli(*command, ok=False)
        self.assertEqual(before, self.log.read_bytes())
        self.assertEqual(set(self.root.iterdir()), {self.log, self.delta})

    def test_failed_replace_is_atomic(self):
        def update(first):
            return search.update_file(self.log, self.delta, first, combine=search.append, report=search.summary)
        self.delta.write_text(json.dumps(self.batch()))
        update(True)
        before = self.log.read_bytes()
        self.delta.write_text(json.dumps(self.batch(at=self.day + self.tick)))
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            update(False)
        self.assertEqual(before, self.log.read_bytes())
        self.assertEqual(set(self.root.iterdir()), {self.log, self.delta})
        update(False)
        self.assertEqual(len(search.load(self.log)["runs"]), 2)

    @unittest.skipUnless(os.environ.get("WENLV_DISCOVERY_RUN"), "需要本人指定的真实搜赛增量")
    def test_read_only_replay(self):
        path = Path(os.environ["WENLV_DISCOVERY_RUN"]).resolve()
        before = path.read_bytes()
        batch = search.load(path)
        command = ("record", self.log, path)
        self.cli(*command, "--confirmed-new")
        saved = self.log.read_bytes()
        self.cli(*command)
        report = self.cli("summary", self.log, "--since", batch["at"])
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["queries"], len(batch["queries"]))
        for row in batch["candidates"]:
            if row["status"] in ("待核", "未开放"):
                self.assertIn(row, report["pending"])
                self.assertIn(row, report["added"])
                self.assertNotIn(row, report["qualified"])
        self.assertEqual(saved, self.log.read_bytes())
        self.assertEqual(search.load(self.log)["runs"], [batch])
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
