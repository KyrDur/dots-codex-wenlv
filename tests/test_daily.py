"""Daily read-only checks. Optional receipt replay never writes to the real queue."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "wenlv-h5-contests" / "scripts"
with patch.object(sys, "path", [str(SOURCE)] + sys.path), patch.object(sys, "dont_write_bytecode", True):
    import daily


class Daily(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "交接"
        self.folder.mkdir()
        self.db = self.root / "制作"
        self.now = datetime.now(daily.BEIJING)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", str(SOURCE / "daily.py"),
                               "--handoff-dir", str(self.folder), "--production-root", str(self.db), "--json", *args],
                              capture_output=True, encoding="utf-8", timeout=20)

    def test_time_boundary(self):
        midnight = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        universal = midnight.astimezone(timezone.utc)
        self.assertEqual(daily.moment(universal.isoformat()).date(), midnight.date())
        self.assertLess(daily.moment(int(universal.timestamp()) - 1).date(), midnight.date())
        with self.assertRaises(ValueError):
            daily.moment(universal.replace(tzinfo=None).isoformat())

    def test_missing_queue_never_created(self):
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.db.exists())
        self.assertNotIn(str(self.root), result.stderr)

    def test_missing_receipts_not_claimed_as_zero(self):
        daily.prod.initialize(self.db, confirmed_new=True)
        path = self.db / "production.sqlite3"
        before = sha256(path.read_bytes()).digest()
        data = json.loads(self.run_cli().stdout)
        self.assertFalse(data["entries"])
        self.assertIsNone(data["today"])
        self.assertIsNone(data["cumulative"])
        self.assertIn("未读取到", daily.render(data))
        self.assertNotIn("投稿 0", daily.render(data))
        self.assertIsNone(data["synced_at"])
        self.assertFalse(data["runs"]["schedules"])
        self.assertIn("自动运行记录待核", daily.render(data))
        self.assertEqual(sha256(path.read_bytes()).digest(), before)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_stop_has_priority(self):
        daily.prod.initialize(self.db, confirmed_new=True)
        stopped = daily.prod.run(["--root", str(self.db), "stop"])
        self.assertEqual(json.loads(self.run_cli().stdout), {"stopped": True})
        other = self.root / "snapshot.json"
        other.write_text(json.dumps(stopped))
        self.db = self.root / "独立制作库"
        daily.prod.initialize(self.db, confirmed_new=True)
        self.assertEqual(json.loads(self.run_cli("--run-log", str(other)).stdout), {"stopped": True})
        other.rename(self.folder / "l4-runs.json")
        self.assertEqual(json.loads(self.run_cli("--run-log", str(other)).stdout), {"stopped": True})

    def test_daily_run_readback(self):
        # Observe the actual CLI execution, without a scheduler or any mail access.
        daily.prod.initialize(self.db, confirmed_new=True)
        identifier = sha256((SOURCE / "daily.py").read_bytes()).hexdigest()
        start = datetime.now(timezone.utc)
        result = self.run_cli()
        end = datetime.now(timezone.utc)
        self.assertEqual(result.returncode, 0)
        run = dict(automation=identifier, started_at=start.isoformat(), finished_at=end.isoformat(), state="DONE")
        schedule = dict(automation_id=identifier)
        snapshot = dict(stopped=False, observed_at=end.isoformat(), provider_evidence_not_inferred_from_schedule=True,
                        schedules={"daily": schedule}, collected_runs=[run, run])
        path = self.root / "snapshot.json"
        path.write_text(json.dumps(snapshot))
        saved = path.read_bytes()
        report = json.loads(self.run_cli("--run-log", str(path)).stdout)["runs"]
        self.assertEqual(path.read_bytes(), saved)
        item = report["schedules"]["daily"]
        self.assertEqual(item["last_success_at"], end.astimezone(daily.BEIJING).isoformat())
        self.assertIsNone(item["enabled"])
        self.assertIsNone(item["next_run_at"])
        self.assertNotIn(identifier, json.dumps(report))
        summary = daily.run_report.summarize
        self.assertEqual(summary(snapshot, end)["schedules"]["daily"]["today"]["succeeded"], 1)
        self.assertFalse(summary(snapshot, start)["schedules"])
        self.assertFalse(summary(dict(snapshot, provider_evidence_not_inferred_from_schedule=False), end)["schedules"])
        self.assertFalse(summary(dict(snapshot, schedules=dict(main=schedule, daily=schedule)), end)["schedules"])
        for rows in ([], [dict(run, finished_at=None)], [run, dict(run, finished_at=start.isoformat())]):
            invalid = summary(dict(snapshot, collected_runs=rows), end)
            self.assertIsNone(invalid["schedules"]["daily"]["today"])
            self.assertNotIn("成功 0", daily.run_report.render(invalid))

    @unittest.skipUnless(os.environ.get("WENLV_DAILY_HANDOFF"), "需要本人指定的原排程运行记录")
    def test_provider_run_replay(self):
        folder = Path(os.environ["WENLV_DAILY_HANDOFF"]).resolve()
        original = folder / "l4-runs.json"
        saved = original.read_bytes()
        watch = daily.read_record(original)
        observed = daily.moment(watch["observed_at"])
        daily.prod.initialize(self.db, confirmed_new=True)
        shutil.copyfile(original, self.folder / "l4-runs.json")
        data = daily.build(self.folder, self.db, observed)
        report = data["runs"]
        self.assertFalse(report["stale"])
        self.assertIn(daily.run_report.render(report), daily.render(data))
        self.assertEqual(report, daily.build(self.folder, self.db, observed, run_log=original)["runs"])
        missing = daily.build(self.folder, self.db, observed, run_log=self.root / "missing")
        self.assertFalse(missing["runs"]["schedules"])
        earlier = daily.run_report.summarize(watch, observed + timedelta(hours=1, seconds=1))
        self.assertTrue(earlier["stale"])
        self.assertNotIn("今日启动", daily.run_report.render(earlier))
        for role in ("main", "patrol"):
            item = report["schedules"][role]
            key = watch["schedules"][role]["automation_id"]
            rows = [row for row in watch["collected_runs"] if row["automation"] == key]
            self.assertNotIn(key, json.dumps(report))
            self.assertEqual(item["last_started_at"], max(daily.moment(r["started"]) for r in rows).isoformat())
            successes = [daily.moment(r["finished"]) for r in rows if r["state"] == "DONE"]
            self.assertEqual(item["last_success_at"], max(successes).isoformat())
            if "next_run_at" not in watch["schedules"][role]:
                self.assertIsNone(item["next_run_at"])
            self.assertEqual(item["today"]["succeeded"], sum(t.date() == observed.date() for t in successes))
            self.assertIsNone(earlier["schedules"][role]["today"])
        for row in watch["collected_runs"]:
            if row["state"] == "BLOCKED" and row["automation"] == watch["schedules"]["main"]["automation_id"]:
                held = dict(watch, collected_runs=[row], observed_at=row["finished"])
                main = daily.run_report.summarize(held, daily.moment(row["finished"]))["schedules"]["main"]
                self.assertEqual(main["today"]["blocked"], 1)
                self.assertIsNone(main["last_success_at"])
                break
        self.assertEqual(saved, original.read_bytes())

    @unittest.skipUnless(os.environ.get("WENLV_DAILY_HANDOFF"), "需要本人指定的排程回读凭据")
    def test_provider_next_run_requires_actual_readback(self):
        folder = Path(os.environ["WENLV_DAILY_HANDOFF"]).resolve()
        source = folder / "v1.3-upgrade" / "activation.json"
        if not source.is_file():
            self.skipTest("未提供排程回读凭据")
        activation = daily.read_record(source)
        watch = daily.read_record(folder / "l4-runs.json")
        now = daily.moment(activation["activated_at_utc"])
        schedules = {item["after"]["id"]: item["after"] for item in activation["automations"]}
        watch.update(observed_at=now.isoformat(), collected_runs=[])
        for role in ("main", "patrol"):
            task = watch["schedules"][role]
            readback = schedules[task["automation_id"]]
            task.update(enabled=readback["is_enabled"], next_run_at=readback["next_run_time"])
            item = daily.run_report.summarize(watch, now)["schedules"][role]
            self.assertIsNone(item["today"])
            self.assertIs(item["enabled"], readback["is_enabled"])
            due = daily.moment(readback["next_run_time"])
            self.assertEqual(item["next_run_at"], due.isoformat())
            self.assertIsNone(daily.run_report.summarize(watch, due)["schedules"][role]["next_run_at"])

    @unittest.skipUnless(os.environ.get("WENLV_DISCOVERY_RUN"), "需要真实搜赛增量")
    def test_search_brief_preserves_counts_and_stop(self):
        daily.prod.initialize(self.db, confirmed_new=True)
        path = self.root / "search.json"
        delta = Path(os.environ["WENLV_DISCOVERY_RUN"])
        daily.discovery.update_file(path, delta, True, combine=daily.discovery.append,
                                    report=daily.discovery.summary)
        before = daily.build(self.folder, self.db, self.now)
        saved = path.read_bytes()
        report = daily.build(self.folder, self.db, self.now, path)
        self.assertEqual(report["today"], before["today"])
        self.assertEqual(report["cumulative"], before["cumulative"])
        self.assertEqual(report["discovery"]["last_run"], daily.moment(
            daily.read_record(delta)["at"]).isoformat())
        self.assertIn(daily.discovery.render(report["discovery"]), daily.render(report))
        self.assertEqual(path.read_bytes(), saved)
        missing = daily.build(self.folder, self.db, self.now, self.root / "missing")
        self.assertNotIn("discovery", missing)
        self.assertIn("检索记录未核实", daily.render(missing))
        daily.prod.run(["--root", str(self.db), "stop"])
        self.assertEqual(daily.build(self.folder, self.db, self.now, path), {"stopped": True})

    def test_links_are_not_read(self):
        path = self.folder / "record"
        try:
            path.symlink_to(SOURCE / "daily.py")
        except OSError:
            self.skipTest("目录不支持符号链接")
        with self.assertRaises(ValueError):
            daily.read_record(path)

    def test_duplicate_keys_and_partial_records(self):
        path = self.folder / "l4-runs.json"
        path.write_bytes(b'{"stopped":true,"stopped":false}')
        with self.assertRaises(ValueError):
            daily.read_record(path)
        daily.prod.initialize(self.db, confirmed_new=True)
        result = self.run_cli()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)["gaps"])

    @unittest.skipUnless(os.environ.get("WENLV_DAILY_HANDOFF") and os.environ.get("WENLV_DAILY_QUEUE"),
                         "需要本人指定的真实交接记录和制作库")
    def test_verified_archive_replay(self):
        folder = Path(os.environ["WENLV_DAILY_HANDOFF"]).resolve()
        db = Path(os.environ["WENLV_DAILY_QUEUE"]).resolve()
        current = daily.build(folder, db, self.now)
        self.assertTrue(current["entries"])
        self.assertFalse(current["stopped"])
        self.assertEqual(current["cumulative"]["works"], len({r["reference"] for r in current["entries"]}))
        for i, src in enumerate(sorted(folder.glob("*/opengame-verified.json"))):
            for n in range(2):
                target = self.folder / f"{i}-{n}"
                target.mkdir()
                for name in ("opengame-verified.json", "opengame-result.json"):
                    shutil.copyfile(src.with_name(name), target / name)
        replay = daily.build(self.folder, db, self.now)
        self.assertEqual(replay["entries"], current["entries"])
        self.assertEqual(replay["today"], current["today"])
        self.assertEqual(replay["cumulative"], current["cumulative"])
        tomorrow = daily.build(self.folder, db, self.now + timedelta(days=1))
        self.assertEqual(tomorrow["today"]["works"], 0)
        self.assertEqual(tomorrow["cumulative"], current["cumulative"])
        for f in self.folder.glob("*/opengame-result.json"):
            f.unlink()
        self.assertFalse(daily.build(self.folder, db, self.now)["entries"])


if __name__ == "__main__":
    unittest.main()
