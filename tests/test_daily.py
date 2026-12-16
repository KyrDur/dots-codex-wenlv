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

    def run_cli(self):
        return subprocess.run([sys.executable, "-I", "-B", str(SOURCE / "daily.py"),
                               "--handoff-dir", str(self.folder), "--production-root", str(self.db), "--json"],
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
        self.assertEqual(sha256(path.read_bytes()).digest(), before)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_stop_has_priority(self):
        daily.prod.initialize(self.db, confirmed_new=True)
        daily.prod.run(["--root", str(self.db), "stop"])
        self.assertEqual(json.loads(self.run_cli().stdout), {"stopped": True})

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
