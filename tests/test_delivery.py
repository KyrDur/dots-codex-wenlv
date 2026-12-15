"""Check the handoff boundary using the actual source tree and a temporary store."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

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


class VersionChecks(unittest.TestCase):
    """Use the package's own source, never a personal order or a live service."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.members = {"delivery.py": (SCRIPTS / "delivery.py").read_bytes(),
                        "scripts/production.py": (SCRIPTS / "production.py").read_bytes()}
        for name, data in self.members.items():
            p = self.dist / name
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(data)
        self.archive = self.root / "source.zip"
        self.checked = self.bundle(self.members)
        self.files = {Path(k).name: production.digest(v) for k, v in self.members.items()}
        self.mapping = {Path(name).name: name for name in self.members}
        self.rows = [dict(path=name, bytes=len(b), sha256=production.digest(b))
                     for name, b in self.members.items()]
        self.platform = self.save("packaging", dict(files=self.rows))
        self.report, self.proof = self.assessment()

    def save(self, label, payload):
        path = self.root / (label + ".json")
        path.write_bytes(production.encoded(payload))
        return path

    def bundle(self, members):
        with ZipFile(self.archive, "w") as z:
            for key, data in members.items():
                z.writestr(key, data)
        raw = self.archive.read_bytes()
        item = dict(sha256=production.digest(raw), bytes=len(raw))
        return dict(order=self.archive.stem, version=1, total=sum(production.LIMITS.values()),
                    threshold=85, artifact=self.archive.name, files={self.archive.name: item},
                    delivery_sha256=production.digest(production.encoded(item)))

    def assessment(self):
        archive_digest = self.checked["files"][self.archive.name]["sha256"]
        proof = self.save("verification", dict(game_sha256=archive_digest, complete=True))
        points = dict(production.LIMITS, stability=production.LIMITS["stability"] - 1)
        report = self.save("assessment", dict(
            order_id=self.checked["order"], version="v1.2", version_accepted=self.checked["version"],
            production_status="accepted", acceptance_status="accepted",
            delivery_sha256=self.checked["delivery_sha256"],
            independent_acceptance=dict(score=sum(points.values()), scores=points, reason=proof.name),
            acceptance_report_sha256=production.digest(proof.read_bytes())))
        return report, proof

    def deployed(self):
        return delivery.deployment_fields(self.checked, self.archive, self.dist, self.platform)

    def fields(self):
        return delivery.acceptance_fields(self.checked, self.report, self.proof)

    def recheck(self, record, files, **extra):
        # The handoff verifier is exercised separately. Isolate the ledger-to-deployment mapping.
        handoff = self.save("handoff", self.checked)
        manifest = dict(delivery={"path": str(handoff)}, key=self.archive.stem, **extra)
        with patch.object(delivery, "validate", return_value=self.checked):
            return delivery.validate_submission(manifest, record, files)

    def test_dist_matches_archive_and_provider(self):
        package = self.deployed()
        self.assertEqual(package["files"], production.snapshot(self.dist))
        self.assertEqual(package["tree_sha256"], production.digest(production.encoded(package["files"])))
        self.save("packaging", dict(ok=True, data=dict(packaging=dict(files=self.rows))))
        self.assertEqual(package["files"], self.deployed()["files"])

    def test_unlisted_missing_and_replaced_assets(self):
        extra = self.dist / self.archive.name
        extra.write_bytes(self.archive.read_bytes())
        with self.assertRaisesRegex(ValueError, "之外"):
            self.deployed()
        extra.unlink()
        asset = self.dist / "delivery.py"
        asset.write_bytes(asset.read_bytes()[::-1])
        with self.assertRaisesRegex(ValueError, "字节"):
            self.deployed()
        asset.unlink()
        with self.assertRaisesRegex(ValueError, "路径"):
            self.deployed()

    def test_replaced_archive(self):
        self.archive.write_bytes(self.archive.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "来源"):
            self.deployed()

    def test_archive_paths_links_and_case_collisions(self):
        link = ZipInfo("shortcut")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for extra in ("../x", "/tmp/x", "C:/x", "folder\\item", "DELIVERY.py", link):
            checked = self.bundle({**self.members, extra: self.members["delivery.py"]})
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                delivery.deployment_fields(checked, self.archive, self.dist)

    def test_platform_rejects_wrong_file_manifest(self):
        first, last = self.rows
        for bad in (dict(files=[first, first]), dict(files=[last]),
                    dict(ok=False, files=self.rows), dict(files=self.rows, changes=[first]),
                    dict(files=[dict(first, bytes=last["bytes"]), last]),
                    dict(files=[dict(first, originalPath=last["path"]), last]),
                    dict(files=[dict(first, sha256=last["sha256"]), last])):
            self.save("packaging", bad)
            with self.assertRaises(ValueError):
                self.deployed()

    def test_separate_scores_and_original_evidence(self):
        record = dict(self.fields(), deployment=self.deployed(), work="delivery.py",
                      production_files=self.mapping)
        self.assertEqual(record["production_score"], self.checked["total"])
        self.assertNotEqual(record["production_score"], record["independent_score"])
        self.assertEqual(self.recheck(record, self.files), self.checked)
        for key in ("score", "production_score", "independent_score", "acceptance", "deployment"):
            with self.subTest(key=key), self.assertRaises((KeyError, ValueError)):
                self.recheck({k: v for k, v in record.items() if k != key}, self.files)
        self.proof.write_bytes(self.proof.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "实玩"):
            self.recheck(record, self.files)

    def test_score_floor_and_wrong_acceptance(self):
        doc = json.loads(self.report.read_bytes())
        audit = doc["independent_acceptance"]
        points = dict(audit["scores"], visual=0)
        for changes in (dict(version_accepted=2), dict(acceptance_status="pending_delivery"),
                        dict(independent_acceptance=dict(audit, reason="")),
                        dict(independent_acceptance=dict(audit, score=audit["score"] - 1)),
                        dict(independent_acceptance=dict(audit, scores=points, score=sum(points.values())))):
            self.save("assessment", {**doc, **changes})
            with self.assertRaises(ValueError):
                self.fields()

    def test_current_handoff_and_conflicting_versions(self):
        data = json.loads(self.report.read_bytes())
        data["order"] = data.pop("order_id")
        data["version"] = data.pop("version_accepted")
        self.save("assessment", data)
        self.assertEqual(self.fields()["order"], data["order"])
        self.save("assessment", dict(data, version_accepted=data["version"], version=data["version"] + 1))
        with self.assertRaisesRegex(ValueError, "版次"):
            self.fields()

    def test_incomplete_playthrough_even_with_new_digest(self):
        data = json.loads(self.proof.read_bytes())
        for change in (dict(complete=False), dict(views=[]),
                       dict(views=[dict(complete=True, page_errors=1)])):
            self.save("verification", {**data, **change})
            report = json.loads(self.report.read_bytes())
            self.save("assessment", dict(report, acceptance_report_sha256=production.digest(self.proof.read_bytes())))
            with self.assertRaisesRegex(ValueError, "实玩"):
                self.fields()

    def test_all_members_must_be_frozen(self):
        record = dict(self.fields(), deployment=self.deployed(), work="delivery.py",
                      production_files=self.mapping)
        for mapping in ({"delivery.py": "delivery.py"},
                        {**self.mapping, "copy.py": "delivery.py"}):
            with self.assertRaisesRegex(ValueError, "映射"):
                self.recheck(dict(record, production_files=mapping),
                             {**self.files, "copy.py": self.files["delivery.py"]})
        bad = {**self.files, "delivery.py": self.files["production.py"]}
        with self.assertRaisesRegex(ValueError, "验收版本"):
            self.recheck(record, bad)
        (self.dist / "extra").write_bytes(self.archive.read_bytes())
        with self.assertRaisesRegex(ValueError, "之外"):
            self.recheck(record, self.files)

    def test_direct_single_score_and_dual_score(self):
        work = self.archive.name
        files = {work: self.checked["files"][work]["sha256"]}
        current = dict(self.fields(), work=work, production_files={work: work})
        self.assertEqual(self.recheck(current, files), self.checked)
        legacy = dict(order=self.checked["order"], version=self.checked["version"],
                      delivery_sha256=self.checked["delivery_sha256"], threshold=self.checked["threshold"],
                      score=self.checked["total"], work=work, production_files={work: work})
        self.assertEqual(self.recheck(legacy, files), self.checked)
        with self.assertRaisesRegex(ValueError, "独立"):
            self.recheck(legacy, files, actions=["deploy", "publish"])
        self.assertEqual(self.recheck(current, files, actions=["deploy", "publish"]), self.checked)
        with self.assertRaisesRegex(ValueError, "分数"):
            self.recheck(dict(legacy, score=current["score"]), files)


if __name__ == "__main__":
    unittest.main()
