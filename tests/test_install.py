"""Exercise only disposable package copies and private temporary targets."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

SOURCE = Path(__file__).resolve().parents[1] / "wenlv-h5-contests"
spec = importlib.util.spec_from_file_location("skill_installer", SOURCE / "scripts/install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallerChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src = self.root / "unpacked" / installer.NAME
        self.dest = self.root / "custom" / installer.NAME
        self.manifest = self.src / installer.MANIFEST
        for name in installer.FILES:
            out = self.src / name
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, out)
        self.rehash()

    def rehash(self):
        rows = []
        for name in sorted(installer.FILES):
            rows.append(hashlib.sha256((self.src / name).read_bytes()).hexdigest() + "  " + name)
        self.manifest.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def invoke(self, *args, ok=True):
        raw = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", str(self.src / "scripts/install.py"),
                              "--dest", str(self.dest), *args], encoding="utf-8", capture_output=True, timeout=45,
                             env=dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root)))
        self.assertEqual(raw.returncode == 0, ok, raw.stderr)
        return json.loads(raw.stdout if ok else raw.stderr)

    def prior_version(self):
        old = (self.src / "SKILL.md").read_bytes()
        self.dest.mkdir(parents=True, mode=0o700)
        (self.dest / "SKILL.md").write_bytes(old)
        return old

    def test_check_no_writes(self):
        result = self.invoke("--check")
        self.assertEqual(result["checked"], len(installer.FILES))
        self.assertEqual(result["status"], "verified")
        self.assertFalse(self.dest.parent.exists())

    def test_default_destination_isolated(self):
        original = self.src / "scripts/install.py"
        with patch.object(installer, "__file__", str(original)), patch.object(sys, "argv", [str(original)]), \
                patch.object(Path, "home", return_value=self.root):
            result = installer.main()
        self.assertEqual(Path(result["dest"]), self.root / ".codex" / "skills" / installer.NAME)
        self.assertEqual(result["status"], "installed")
        self.assertFalse((self.root / ".wenlv-private").exists())

    def test_installs_only_manifest_paths_and_idempotent(self):
        private = ("binding.json", "scripts/replies.sqlite3", "scripts/mail_guard.sqlite3",
                   "scripts/archive.json", "scripts/report.xlsx", "scripts/local.mjs")
        for name in private:
            (self.src / name).write_bytes(os.urandom(16))
        result = self.invoke()
        self.assertEqual(result["status"], "installed")
        self.assertEqual(installer.installed(self.dest), installer.verify(self.src))
        self.assertEqual(self.invoke()["status"], "unchanged")
        for name in private:
            self.assertFalse((self.dest / name).exists())
        if hasattr(os, "getuid"):
            self.assertFalse(any(p.stat().st_mode & 0o077 for p in self.dest.rglob("*")))

    def test_fail_closed_tamper(self):
        for name in ("scripts/ledger.py", "scripts/workbook.mjs", "scripts/archive.py",
                     "scripts/mail_guard.py", "references/mail.md"):
            with self.subTest(name=name):
                path = self.src / name
                original = path.read_bytes()
                path.write_bytes(os.urandom(16))
                self.invoke(ok=False)
                self.assertFalse(self.dest.exists())
                path.write_bytes(original)

    def test_fail_closed_manifest(self):
        original = self.manifest.read_text(encoding="utf-8")
        sha = hashlib.sha256(original.encode()).hexdigest()
        for bad in (original + original, original.split("\n", 1)[1], original + sha + "  ../outside\n",
                    original + sha + "  binding.json\n", original + sha + "  scripts/unknown.py\n"):
            with self.subTest(length=len(bad)):
                self.manifest.write_text(bad, encoding="utf-8")
                self.invoke(ok=False)
                self.assertFalse(self.dest.exists())

    @unittest.skipIf(os.name == "nt", "Creating links requires Windows account privileges")
    def test_no_link_sources_or_destination(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.dest.parent.mkdir()
        self.dest.symlink_to(outside, target_is_directory=True)
        self.invoke("--upgrade", ok=False)
        self.assertEqual(list(outside.iterdir()), [])
        self.dest.unlink()
        (self.src / "references").rename(outside / "refs")
        (self.src / "references").symlink_to(outside / "refs", target_is_directory=True)
        self.invoke(ok=False)
        self.assertFalse(self.dest.exists())

    def test_existing_version_protected_and_backup_verified(self):
        old = self.prior_version()
        self.invoke(ok=False)
        self.assertEqual(installer.installed(self.dest), {"SKILL.md": old})
        result = self.invoke("--upgrade")
        self.assertEqual(result["status"], "upgraded")
        with zipfile.ZipFile(result["backup"]) as backup:
            self.assertEqual(backup.namelist(), [installer.NAME + "/SKILL.md"])
            self.assertEqual(backup.read(backup.namelist()[0]), old)
        self.assertEqual(installer.installed(self.dest), installer.verify(self.src))

    def test_protect_unknown_destination_files(self):
        self.prior_version()
        user_data = self.dest / "binding.json"
        prior = os.urandom(32)
        user_data.write_bytes(prior)
        self.invoke("--upgrade", ok=False)
        self.assertEqual(user_data.read_bytes(), prior)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_rollback_on_failed_postinstall_read(self):
        original = self.prior_version()
        read = installer.installed

        def reject(target):
            result = read(target)
            if target == self.dest and "SHA256SUMS" in result:
                raise ValueError("post-install integrity check failed")
            return result

        with patch.object(installer, "installed", side_effect=reject):
            with self.assertRaisesRegex(ValueError, "post-install integrity"):
                installer.install(self.src, self.dest, upgrade=True)
        self.assertEqual(read(self.dest), {"SKILL.md": original})
        self.assertEqual(len(list(self.dest.parent.glob(".wenlv-backup-*.zip"))), 1)

    def test_fallback_rollback(self):
        with patch.object(installer, "exchange", return_value=False):
            self.test_rollback_on_failed_postinstall_read()


if __name__ == "__main__":
    unittest.main()
