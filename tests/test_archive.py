"""Isolated checks for the archive schema and optional read-only replay."""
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
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path), patch.object(sys, "dont_write_bytecode", True):
    import archive


class Archive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dest, self.delta = self.root / "archive.json", self.root / "delta.json"
        midnight = datetime.now(archive.BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        self.now = midnight.isoformat()
        self.utc = midnight.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        self.before = (midnight - timedelta(seconds=1)).isoformat()
        self.work = {name: name for name in ("key", "title", "contest", "source", "status", "reference")}
        self.work["submitted_at"] = self.before
        self.event = dict(key=self.work["key"], at=self.before, stage="stage", source="source")
        self.base = dict(as_of=self.now, works=[self.work], history=[self.event])

    def cli(self, *args, ok=True):
        proc = subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / "archive.py"), *args],
                              capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        self.assertNotIn(str(self.root), proc.stderr)
        if ok:
            return json.loads(proc.stdout)
        self.assertFalse(proc.stdout)

    def test_first_write_and_replay(self):
        self.delta.write_text(json.dumps(self.base))
        args = ("merge", str(self.dest), str(self.delta))
        self.cli(*args, ok=False)
        self.assertFalse(self.dest.exists())
        result = self.cli(*args, "--confirmed-new")
        self.assertIsNone(result["today"]["amounts"])
        self.assertIsNone(result["cumulative"]["awarded_works"])
        if hasattr(os, "getuid"):
            self.assertFalse(self.dest.stat().st_mode & 0o077)
        before = self.dest.read_bytes()
        self.cli(*args, "--confirmed-new", ok=False)
        self.assertEqual(result, self.cli(*args))
        self.assertEqual(result, self.cli("summary", str(self.dest)))
        self.delta.write_text('{"as_of":null,"as_of":null}')
        self.cli(*args, ok=False)
        self.assertEqual(self.dest.read_bytes(), before)

    def test_pending_and_update_preserve_data(self):
        pending = dict(self.work)
        del pending["reference"], pending["submitted_at"]
        original = dict(self.base, works=[pending])
        self.assertIsNone(archive.summary(archive.merge(None, original))["cumulative"]["works"])
        patch_row = dict(key=pending["key"], submitted_at=self.utc, reference=self.work["reference"])
        delta = dict(self.base, works=[patch_row], history=[dict(self.event, at=self.now)])
        updated = archive.merge(original, delta)
        self.assertEqual(updated["works"], [dict(pending, **patch_row)])
        self.assertEqual(archive.summary(updated)["today"]["works"], 1)
        self.assertEqual(len(updated["history"]), 2)
        alternate = dict(delta, works=[dict(patch_row, submitted_at=self.now)],
                         history=[dict(self.event, at=self.utc)])
        self.assertEqual(archive.merge(updated, alternate), updated)

    def test_conflicting_or_stale_delta_fails(self):
        for row in (dict(reference="other"), dict(reference=""), dict(status=None),
                    dict(submitted_at=self.now), dict(amount=1), dict(award="award")):
            delta = dict(self.base, works=[dict(row, key=self.work["key"])],
                         history=[dict(self.event, at=self.now)])
            with self.assertRaises(ValueError):
                archive.merge(self.base, delta)
        for delta in (dict(self.base, as_of=self.before),
                      dict(self.base, works=[self.work, self.work]),
                      dict(self.base, works=[dict(self.work, status="other")]),
                      dict(self.base, history=[dict(self.event, source="other")]),
                      dict(self.base, history=[dict(self.event, key="other")]),
                      dict(self.base, works=[dict(self.work, key="other")],
                           history=[dict(self.event, key="other")])):
            with self.assertRaises(ValueError):
                archive.merge(self.base, delta)
        latest = dict(self.base, history=[dict(self.event, at=self.now)])
        with self.assertRaises(ValueError):
            archive.merge(latest, dict(self.base, works=[dict(self.work, status="other")]))

    def test_currencies_and_day_boundary(self):
        rows, events = [], []
        for i, values in enumerate((("USD", 0.1), ("USD", 0.2), ("CNY", 1), None)):
            key = str(i)
            row = dict(self.work, key=key, reference=key, awarded_at=self.utc, award="award")
            if values:
                row["currency"], row["amount"] = values
            rows.append(row)
            events.append(dict(self.event, key=key, at=self.now))
        stats = archive.summary(archive.merge(None, dict(self.base, works=rows, history=events)))
        self.assertEqual(stats["today"]["works"], 0)
        self.assertEqual(stats["cumulative"]["works"], 4)
        self.assertEqual(stats["cumulative"]["contests"], 1)
        self.assertEqual(stats["today"]["awarded_works"], 4)
        self.assertEqual(stats["today"]["amounts"], {"USD": "0.3", "CNY": "1"})
        self.assertEqual(stats["today"]["unpriced_awards"], 1)

    def test_exclusive_write_and_no_links(self):
        self.delta.write_text(json.dumps(self.base))
        archive.update_file(self.dest, self.delta, True)
        before = self.dest.read_bytes()
        with patch.object(archive.os, "replace", side_effect=OSError):
            self.delta.write_text(json.dumps(dict(self.base, history=[dict(self.event, at=self.now)])))
            with self.assertRaises(OSError):
                archive.update_file(self.dest, self.delta, False)
        self.assertEqual(self.dest.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), {self.dest, self.delta})
        try:
            link = self.root / "link"
            link.symlink_to(self.dest)
        except OSError:
            self.skipTest("目录不支持符号链接")
        with self.assertRaises(ValueError):
            archive.update_file(link, self.delta, False)
        self.assertEqual(self.dest.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("WENLV_ARCHIVE_FILE"), "需要本人指定的真实参赛档案")
    def test_read_only_replay(self):
        path = Path(os.environ["WENLV_ARCHIVE_FILE"])
        before = path.read_bytes()
        data = archive.load(path)
        result = archive.update_file(self.dest, path, True)
        self.assertEqual(result, archive.update_file(self.dest, path, False))
        self.assertEqual(result, self.cli("summary", str(path)))
        self.assertEqual(result["tracked_works"], len(data["works"]))
        self.assertEqual(archive.load(self.dest), data)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
