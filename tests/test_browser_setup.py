"""Offline checks for dependency selection, integrity and installation boundaries."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "wenlv-h5-contests/scripts/browser_setup.py"
spec = importlib.util.spec_from_file_location("browser_setup", SCRIPT)
browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browser)


class BrowserSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.dest = self.root / ("driver-" + browser.VERSION)
        self.patch(browser, "drivers", return_value=[])
        self.patch(browser, "browsers", return_value=[])
        self.client = self.patch(browser, "build_opener").return_value
        self.run = self.patch(browser, "run", side_effect=AssertionError("unexpected process"))

    def patch(self, obj, name, **kwargs):
        change = patch.object(obj, name, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    @staticmethod
    def write_wheel(path):
        # Files cannot run. The process boundary is replaced explicitly in each test.
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("playwright/__init__.py", "")
            z.writestr("playwright/driver/" + browser.NODE, "")
            p = "playwright/driver/package/"
            z.writestr(p + "package.json", json.dumps(dict(name="playwright-core", version=browser.VERSION)))
            for name in ("index.js", "cli.js"):
                z.writestr(p + name, "")

    @staticmethod
    def completed(code=0, stderr=b""):
        out = json.dumps(dict(node="v20.0.0", chromium="100.0", executablePath="")).encode()
        return subprocess.CompletedProcess([], code, stdout=out, stderr=stderr)

    def test_inspection_without_node_is_offline_and_leaves_directory_untouched(self):
        result = browser.ensure_browser(self.root, False)
        self.assertFalse(result["ready"])
        self.assertEqual(result["env"], {})
        self.assertEqual([], list(self.root.iterdir()))
        self.client.open.assert_not_called()
        self.run.assert_not_called()

    def test_private_driver_works_without_external_node_or_npm(self):
        self.patch(browser, "download_wheel", side_effect=self.write_wheel)
        self.run.side_effect = [self.completed(), self.completed()]
        with patch.dict(os.environ, PATH="", NODE_OPTIONS="excluded_value", ACCESS_KEY="excluded_value"):
            first = browser.ensure_browser(self.root, True)
            browser.drivers.return_value = [(self.dest / browser.NODE, self.dest / "package")]
            again = browser.ensure_browser(self.root, True)
        self.assertTrue(first["ready"], first)
        self.assertEqual(first["installed"], ["playwright-driver"])
        self.assertEqual(again["installed"], [])
        self.assertEqual(first["env"], again["env"])
        self.assertNotIn("excluded_value", json.dumps(first))
        self.assertEqual(first["env"]["PATH"].split(os.pathsep)[0], str(self.dest))
        self.assertEqual(first["env"]["PLAYWRIGHT_MODULE"], str(self.dest / "package"))
        self.assertEqual(list(self.root.iterdir()), [self.dest])
        self.assertEqual(self.run.call_count, 2)
        self.assertIn("chromiumSandbox:true", self.run.call_args.args[1][1])
        self.assertIn("offline:true", self.run.call_args.args[1][1])
        self.assertIn(".click()", self.run.call_args.args[1][1])

    def test_chromium_install_is_private_and_must_pass_another_probe(self):
        self.patch(browser, "download_wheel", side_effect=self.write_wheel)
        self.run.side_effect = [self.completed(3), self.completed(), self.completed(3)]
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertIn("点击", result["error"])
        self.assertEqual(self.run.call_count, 3)
        call = self.run.call_args_list[1]
        self.assertEqual(call.args[1][1:], ["install", "--only-shell", "chromium"])
        self.assertEqual(call.args[2]["PLAYWRIGHT_BROWSERS_PATH"], str(self.root / "browsers"))
        self.assertEqual(call.kwargs["work"], self.root)

    def test_host_failure_never_disables_sandbox_or_runs_system_install(self):
        self.patch(browser, "download_wheel", side_effect=self.write_wheel)
        self.run.side_effect = [self.completed(3, b"No usable sandbox! private")]
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertIn("沙箱", result["error"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(self.run.call_count, 1)

    def metadata(self, url):
        self.patch(browser.platform, "system", return_value="Linux")
        self.patch(browser.platform, "machine", return_value="aarch64")
        pin = base64.b64decode(browser.WHEELS["Linux", "arm64"]).hex()
        release = dict(urls=[dict(url=url, digests={"sha256": pin})])
        self.client.open.side_effect = [io.BytesIO(json.dumps(release).encode()), io.BytesIO(b"")]

    def test_unapproved_download_host_rejected_before_transfer(self):
        self.metadata("https://files.pythonhosted.org.invalid/packages/browser.whl")
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertEqual(self.client.open.call_count, 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_download_digest_checked_before_unpacking(self):
        self.metadata("https://files.pythonhosted.org/packages/browser.whl")
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertIn("SHA-256", result["error"])
        self.assertEqual(self.client.open.call_count, 2)
        self.assertFalse(list(self.root.iterdir()))
        self.run.assert_not_called()

    def test_connection_error_details_stay_private(self):
        self.client.open.side_effect = OSError("private")
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertNotIn("private", json.dumps(result))
        self.assertFalse(list(self.root.iterdir()))

    @unittest.skipIf(os.name == "nt", "Windows links require privileges")
    def test_cache_symlink_does_not_redirect_installation(self):
        (self.root / "browsers").symlink_to(self.root.parent, target_is_directory=True)
        result = browser.ensure_browser(self.root, True)
        self.assertFalse(result["ready"])
        self.assertIn("链接", result["error"])
        self.client.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
