"""Only use disposable HOME directories. Opt in to one real PyPI install with WENLV_TEST_PYPI=1."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "wenlv-h5-contests"
SCRIPT = SOURCE / "scripts/python_setup.py"
spec = importlib.util.spec_from_file_location("python_setup", SCRIPT)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class PythonSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "私有 home"
        self.home.mkdir(mode=0o700)
        self.root = self.home / "runtime"
        self.root.mkdir(mode=0o700)
        self.venv = self.root / "venv"

    def test_dry_run_uses_actual_imports_without_writes(self):
        probe = setup._probe(sys.executable, self.root)
        result = setup.ensure_python(self.root, False)
        self.assertEqual(result["issues"], probe["issues"])
        self.assertEqual(result["ready"], not probe["issues"])
        self.assertEqual(result["python"], sys.executable)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_current_interpreter_needs_no_network_or_new_directory(self):
        with patch.object(setup, "_probe", return_value={"issues": []}), patch.object(setup, "_run") as run:
            result = setup.ensure_python(self.root, True)
        self.assertTrue(result["ready"])
        self.assertEqual(result["status"], "current")
        run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_inherited_pythonpath_config_or_credentials(self):
        names = ["PYTHONPATH", "PYTHONHOME", "PIP_EXTRA_INDEX_URL", "UV_INDEX", "HTTP_PROXY", "TOKEN"]
        with patch.dict(os.environ, {key: os.urandom(8).hex() for key in names}):
            code = ("import json, os; print(json.dumps([sorted(os.environ), os.environ['HOME'], "
                    "os.environ['PIP_CONFIG_FILE']]))")
            raw = setup._run([sys.executable, *setup.FLAGS, "-c", code], self.root)
        keys, home, config = json.loads(raw)
        self.assertTrue(set(names).isdisjoint(keys))
        self.assertEqual(home, str(self.root))
        self.assertEqual(config, os.devnull)

    def test_reject_unapproved_package_directives(self):
        file = self.home / "requirements.txt"
        file.write_bytes(setup.REQUIREMENTS.read_bytes() + b"\n-r other.txt\n")
        with patch.object(setup, "REQUIREMENTS", file), patch.object(setup, "_run") as run:
            self.assertFalse(setup.ensure_python(self.root, True)["ready"])
        run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_reject_unsafe_roots_before_subprocess(self):
        paths = [Path("runtime"), SOURCE, SOURCE / "scripts", self.root / ".." / "runtime"]
        if hasattr(os, "getuid"):
            self.root.chmod(0o777)
            paths.append(self.root)
        with patch.object(setup, "_run") as run:
            for root in paths:
                with self.subTest(root=root):
                    self.assertFalse(setup.ensure_python(root, True)["ready"])
        run.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Link creation requires Windows account privileges")
    def test_reject_redirected_directories_and_preserve_other_files(self):
        other = self.home / "other"
        other.mkdir(mode=0o700)
        link = self.home / "link"
        link.symlink_to(self.root, target_is_directory=True)
        self.venv.symlink_to(other, target_is_directory=True)
        with patch.object(setup, "_probe", return_value={"issues": ["tzdata"]}) as probe:
            self.assertFalse(setup.ensure_python(link, True)["ready"])
            probe.assert_not_called()
            self.assertFalse(setup.ensure_python(self.root, True)["ready"])
            probe.assert_called_once()
        self.assertTrue(self.venv.is_symlink())
        self.assertEqual(list(other.iterdir()), [])

    def test_never_overwrites_unknown_environment(self):
        self.venv.mkdir(mode=0o700)
        existing = self.venv / "keep"
        value = os.urandom(8)
        existing.write_bytes(value)
        with patch.object(setup, "_probe", return_value={"issues": ["tzdata"]}):
            self.assertFalse(setup.ensure_python(self.root, True)["ready"])
        self.assertEqual(existing.read_bytes(), value)

    @unittest.skipIf(os.name == "nt", "Link creation requires Windows account privileges")
    def test_venv_with_redirected_library_is_not_executed(self):
        self.venv.mkdir(mode=0o700)
        (self.venv / "bin").mkdir(mode=0o700)
        (self.venv / "bin/python").symlink_to(getattr(sys, "_base_executable", sys.executable))
        config = self.venv / "pyvenv.cfg"
        config.write_text("include-system-site-packages = false\n", encoding="utf-8")
        config.chmod(0o600)
        library = self.venv / "lib"
        library.mkdir(mode=0o700)
        (library / "site-packages").symlink_to(self.home, target_is_directory=True)
        with patch.object(setup, "_probe", return_value={"issues": ["tzdata"]}) as probe:
            self.assertFalse(setup.ensure_python(self.root, True)["ready"])
            probe.assert_called_once_with(sys.executable, self.root)

    def test_network_failure_and_verification_failure_are_retryable(self):
        missing = {"issues": ["tzdata"]}
        with patch.object(setup, "_probe", side_effect=[missing] * 7 + [{"issues": []}]), \
                patch.object(setup, "_venv_python", return_value=sys.executable), \
                patch.object(setup, "_create", return_value=True), \
                patch.object(setup, "_install", side_effect=["install_failed", "installed", "installed"]):
            for status in ("install_failed", "verification_failed"):
                result = setup.ensure_python(self.root, True)
                self.assertEqual(result["status"], status)
                self.assertFalse(result["ready"])
                self.assertTrue(result["next"])
                self.assertNotIn(str(self.home), str(result))
                self.assertEqual(list(self.root.iterdir()), [])
            self.assertEqual(setup.ensure_python(self.root, True)["status"], "installed")

    def test_no_ensurepip_targets_only_new_environment(self):
        library = self.venv / "site-packages"
        library.mkdir(mode=0o700, parents=True)
        data = {"purelib": str(library), "issues": ["tzdata"]}
        with patch.object(setup, "_run", side_effect=[None, b"", b""]) as run:
            result = setup._install(sys.executable, self.home, self.venv, data, setup.APPROVED)
        self.assertEqual(result, "installed")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--target") + 1], str(library))
        self.assertEqual(args[args.index("--index-url") + 1], "https://pypi.org/simple")
        self.assertIn("--only-binary=:all:", args)
        if os.name != "nt":
            self.assertIn("tzdata", args)
        data["purelib"] = str(self.home)
        with patch.object(setup, "_run", side_effect=[None, b""]), self.assertRaises(ValueError):
            setup._install(sys.executable, self.home, self.venv, data, setup.APPROVED)

    def test_no_venv_and_no_pip_can_use_uv(self):
        with patch.object(setup, "_uv", return_value="uv"), \
                patch.object(setup, "_run", side_effect=[None, b"", None, None, b""]) as run:
            self.assertTrue(setup._create(self.venv, self.home))
            result = setup._install(sys.executable, self.home, self.venv, {"issues": []}, setup.APPROVED)
        self.assertEqual(result, "installed")
        self.assertIn("--offline", run.call_args_list[1].args[0])
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--python") + 1], sys.executable)
        self.assertIn("--no-config", args)

    @unittest.skipUnless(os.environ.get("WENLV_TEST_PYPI") == "1", "PyPI network access is opt-in")
    def test_live_clean_home_install_and_reuse(self):
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), PATH=os.defpath,
                   TMPDIR=str(self.home), TMP=str(self.home), TEMP=str(self.home))
        clean = self.home / "empty"
        subprocess.run([sys.executable, *setup.FLAGS, "-m", "venv", "--without-pip", str(clean)],
                       cwd=self.home, env=env, timeout=45, check=True)
        python = clean / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        code = """
import json, runpy, sys
from pathlib import Path
ensure = runpy.run_path(sys.argv[1])['ensure_python']
print(json.dumps(ensure(Path(sys.argv[2]), sys.argv[3] == '1')))
"""
        for install, expected in (("0", "missing"), ("1", "installed"), ("1", "reused"), ("0", "reused")):
            raw = subprocess.check_output([str(python), *setup.FLAGS, "-c", code, str(SCRIPT),
                                           str(self.root), install], env=env, cwd=self.home, timeout=360)
            result = json.loads(raw)
            self.assertEqual(result["status"], expected, result)
            self.assertEqual(result["ready"], expected != "missing")
            if result["ready"]:
                self.assertIn(self.venv, Path(result["python"]).parents)
                self.assertEqual(setup._probe(result["python"], self.home)["issues"], [])
        self.assertEqual(list(self.root.iterdir()), [self.venv])


if __name__ == "__main__":
    unittest.main()
