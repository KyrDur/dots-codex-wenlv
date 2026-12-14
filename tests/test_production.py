"""Use the repository's own files for isolated queue and integrity checks."""

from concurrent.futures import ThreadPoolExecutor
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

    def request(self):
        data = self.base / "request.json"
        data.write_text(json.dumps(self.request_data), encoding="utf-8")
        return self.go("request", self.job, str(data))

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
        self.request()
        token = self.go("claim", self.job)["token"]
        with self.assertRaisesRegex(ValueError, "未达标"):
            self.go("deliver", self.job, token)
        self.assertEqual(0, self.go("status", self.job)["version"])

    @unittest.skipUnless(hasattr(os, "getuid"), "Requires POSIX permissions")
    def test_private_directory_mode(self):
        self.root.mkdir()
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.request()

    def test_cli_env(self):
        env = dict(os.environ, WENLV_PRODUCTION_ROOT=str(self.root))
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "list"], env=env,
                                capture_output=True, check=True, timeout=30)
        self.assertEqual({"stopped": False, "orders": []}, json.loads(result.stdout))
        self.assertTrue((self.root / "production.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
