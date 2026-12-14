"""Offline plan validation. The tests never launch a browser or open a work file."""

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "wenlv-h5-contests/scripts/playcheck.py"
spec = importlib.util.spec_from_file_location("playcheck", SCRIPT)
playcheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(playcheck)

ACTION = {"button": "下一步"}
RESULT = {"expect_button": "返回"}


def plan_bytes(steps):
    return json.dumps({
        "version": hashlib.sha256(SCRIPT.read_bytes()).hexdigest(),
        "steps": steps,
        "viewports": [{"width": 390, "height": 844, "touch": True}],
    }).encode()


class CheckPlan(unittest.TestCase):
    def test_uses_button_name_and_verifies_result(self):
        steps = [ACTION, RESULT]
        self.assertEqual(playcheck.parse_plan(plan_bytes(steps))["steps"], steps)

    def test_no_external_commands_or_selectors(self):
        for op in ("evaluate", "url", "shell", "css", "file", "upload"):
            with self.subTest(op=op), self.assertRaises(ValueError):
                playcheck.parse_plan(plan_bytes([ACTION, {op: op}, RESULT]))

    def test_requires_result_after_last_action(self):
        for steps in ([RESULT, ACTION], [RESULT, RESULT], [ACTION, RESULT, ACTION]):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                playcheck.parse_plan(plan_bytes(steps))

    def test_rejects_duplicate_fields(self):
        raw = plan_bytes([ACTION, RESULT])
        with self.assertRaises(ValueError):
            playcheck.parse_plan(raw.replace(b'"touch": true', b'"touch": true, "touch": false'))

    def test_rejects_ambiguous_or_unsafe_screenshots(self):
        for names in (["../outside"], ["start"], ["end"], ["failure"], ["a", "A"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                playcheck.parse_plan(plan_bytes([ACTION] + [{"shot": n} for n in names] + [RESULT]))

    def test_rejects_malformed_viewports(self):
        raw = plan_bytes([ACTION, RESULT])
        for bad in (b"4000", b"true", b"0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                playcheck.parse_plan(raw.replace(b'"width": 390', b'"width": ' + bad))

    def test_rejects_unlisted_keyboard_shortcut(self):
        playcheck.parse_plan(plan_bytes([{"key": "Tab"}, RESULT]))
        with self.assertRaises(ValueError):
            playcheck.parse_plan(plan_bytes([{"key": "Control+O"}, RESULT]))

    def check_preflight_failure(self, output_exists):
        # Both checks take place before the runner interprets the input as HTML.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report"
            plan = Path(tmp) / "plan.json"
            plan.write_bytes(plan_bytes([ACTION, RESULT]))
            if output_exists:
                out.mkdir()
            source = SCRIPT if output_exists else plan
            pin = hashlib.sha256(source.read_bytes()).hexdigest()
            with patch.object(playcheck, "execute", side_effect=AssertionError("unexpected browser")), \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                code = playcheck.main(["--html", str(SCRIPT), "--sha256", pin,
                                       "--plan", str(plan), "--out", str(out)])
            self.assertEqual(code, 2)
            if output_exists:
                self.assertEqual(list(out.iterdir()), [])
            else:
                self.assertIn("摘要", errors.getvalue())
                self.assertFalse(out.exists())

    def test_refuses_existing_output(self):
        self.check_preflight_failure(output_exists=True)

    def test_does_not_run_mismatched_bytes(self):
        self.check_preflight_failure(output_exists=False)


if __name__ == "__main__":
    unittest.main()
