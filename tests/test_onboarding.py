"""Exercise first-run guidance in private temporary homes without network or live dispatch."""
from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "wenlv-h5-contests"
with patch.object(sys, "path", [str(SOURCE / "scripts")] + sys.path), \
        patch.object(sys, "dont_write_bytecode", True):
    import bridge
    import connect
    import install
    import production


class Onboarding(unittest.TestCase):
    def replace(self, change):
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = bridge.private(self.home / "runtime", True)
        self.queue = self.home / "production"
        self.replace(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                WENLV_PRODUCTION_ROOT=str(self.queue)))
        self.source = self.home / install.NAME
        lines = []
        for name in sorted(install.FILES):
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, target)
            lines.append(bridge.sha(target.read_bytes()) + "  " + name)
        (self.source / install.MANIFEST).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.info = bridge.manifest(self.source)
        self.replace(patch.object(connect, "SOURCE", self.source))
        self.healthy = dict(dependencies_ready=True, python=dict(ready=True, status="current"),
                            browser=dict(ready=True, error=""))
        self.readiness = self.replace(patch.object(connect, "readiness", return_value=self.healthy))
        self.status = self.replace(patch.object(bridge, "codex_status", return_value=(None, "missing")))
        self.invoke = self.replace(patch.object(bridge, "invoke", side_effect=AssertionError("unexpected task")))

    def run_action(self, action, **params):
        args = SimpleNamespace(action=action, **params)
        with connect.exclusive(self.root):
            return connect.connect(args, self.root, self.info)

    def guide(self, *, work=False, verify=False, native=False):
        return self.run_action("guide", work=work, verify=verify, native_available=native)

    def resume(self, ticket, native=False):
        return self.run_action("resume", ticket=ticket, native_available=native, wait_seconds=0)

    def finish(self, request):
        report = bridge.reply(Path(request["work"]) / install.NAME)
        return self.run_action("finish", id=request["id"], task_ref=self.id(), **report)

    def assert_no_issue(self):
        self.invoke.assert_not_called()
        self.assertIsNone(connect.active(self.root))
        self.assertFalse((self.root / "links").exists())

    def test_bare_attachment_checks_without_delegating(self):
        self.status.return_value = (sys.executable, "ready")
        result = self.guide(native=True)
        self.assertNotIn("dot", result)
        self.assertFalse(result["codex_verified"])
        self.assertFalse(self.queue.exists())
        self.assert_no_issue()

    def test_missing_cli_and_sign_in_have_distinct_next_steps(self):
        messages = []
        for reason in ("missing", "login_required"):
            self.status.return_value = (None, reason)
            pending = self.guide(work=True)
            self.assertEqual("cli_unavailable", pending["state"])
            self.assertFalse(pending["ready"])
            prompt = pending["onboarding"]["message"]
            self.assertTrue(prompt.strip())
            self.assertNotIn(str(self.home), prompt)
            messages.append(prompt)
        self.assertNotEqual(*messages)
        self.assert_no_issue()

    def test_detection_cannot_gain_work_permission_on_resume(self):
        waiting = self.guide()
        request = self.resume(waiting["onboarding"]["ticket"], native=True)
        self.assertNotIn("dot", request)
        self.assertFalse(request["codex_verified"])
        self.assert_no_issue()

    def test_login_change_advances_original_request_once(self):
        self.status.return_value = (None, "login_required")
        ticket = self.guide(work=True)["onboarding"]["ticket"]
        self.status.side_effect = [(None, "login_required"), (sys.executable, "ready")]
        self.invoke.side_effect = lambda exe, work: (self.id(), bridge.reply(work / install.NAME))
        with patch("time.sleep") as pause:
            result = self.run_action("resume", ticket=ticket, native_available=False, wait_seconds=120)
        self.assertTrue(pause.called)
        self.assertTrue(result["receipt"]["file_verified"])
        self.assertEqual("screen_and_dispatch", result["dot"]["action"])
        self.assertEqual("continue_work", result["onboarding"]["action"])
        repeated = self.resume(ticket)
        self.assertFalse(repeated["ready"])
        self.assertEqual("check_existing", repeated["dot"]["action"])
        self.invoke.assert_called_once()

    def test_interrupted_cli_run_is_only_checked_on_reconnect(self):
        ticket = self.guide(work=True)["onboarding"]["ticket"]
        self.status.return_value = (sys.executable, "ready")
        self.invoke.side_effect = ConnectionError()
        first = self.run_action("resume", ticket=ticket, native_available=False, wait_seconds=120)
        repeated = self.resume(ticket, native=True)
        self.assertEqual(first["id"], repeated["id"])
        for result in (first, repeated):
            self.assertEqual("check_previous_task", result["state"])
            self.assertEqual("verify_original_task", result["onboarding"]["action"])
            self.assertFalse(result["ready"])
        self.invoke.assert_called_once()
        self.assertEqual(1, len(list((self.root / "links").iterdir())))

    def test_wait_is_bounded_and_keeps_ticket_when_still_signed_out(self):
        self.status.return_value = (None, "login_required")
        ticket = self.guide(verify=True)["onboarding"]["ticket"]
        for seconds in (-1, 301):
            with self.assertRaises(ValueError):
                self.run_action("resume", ticket=ticket, native_available=False, wait_seconds=seconds)
        waiting = self.run_action("resume", ticket=ticket, native_available=False, wait_seconds=1)
        self.assertEqual(waiting["state"], "cli_unavailable")
        self.assertEqual(waiting["onboarding"]["ticket"], ticket)
        self.assert_no_issue()
        self.assertEqual("native_task_required", self.resume(ticket, native=True)["state"])

    def test_missing_dependencies_keep_scope_until_native_receipt(self):
        self.readiness.return_value = dict(self.healthy, dependencies_ready=False,
                                           browser=dict(ready=False, error="Chromium 安装或启动超时"))
        waiting = self.guide(work=True, native=True)
        self.assertEqual("missing_dependencies", waiting["state"])
        self.assertTrue(waiting["onboarding"]["message"])
        self.assert_no_issue()
        self.readiness.return_value = self.healthy
        request = self.resume(waiting["onboarding"]["ticket"], native=True)
        self.assertEqual("native_task_required", request["state"])
        self.assertFalse(request["codex_verified"])
        self.assertEqual("screen_only", request["dot"]["action"])
        final = self.finish(request)
        self.assertEqual("verified", final["state"])
        self.assertTrue(final["receipt"]["file_verified"])
        self.assertEqual("screen_and_dispatch", final["dot"]["action"])
        self.assertFalse(final["dot"]["grants_outbound"] or final["dot"]["grants_schedule"])
        self.assertFalse(self.queue.exists())

    def test_native_finish_must_use_original_queue_and_unchanged_evidence(self):
        request = self.guide(work=True, native=True)
        proof = bridge.reply(Path(request["work"]) / install.NAME)
        args = dict(id=request["id"], task_ref=self.id(), **proof)
        self.readiness.return_value = dict(self.healthy, dependencies_ready=False,
                                           python=dict(ready=False, status="no_installer"))
        interrupted = self.run_action("finish", **args)
        self.assertEqual(interrupted["onboarding"]["retry"], "finish")
        self.assertEqual(interrupted["onboarding"]["step"], "no_installer")
        self.readiness.return_value = self.healthy
        with patch.dict(os.environ, WENLV_PRODUCTION_ROOT=str(self.home / "changed")):
            with self.assertRaisesRegex(ValueError, "制作库"):
                self.run_action("finish", **args)
        self.assertTrue(self.run_action("finish", **args)["ready"])

    def test_history_does_not_hide_missing_access_on_a_new_request(self):
        self.finish(self.guide(verify=True, native=True))
        self.status.return_value = (None, "login_required")
        repeat = self.guide(work=True)
        self.assertEqual(repeat["state"], "cli_unavailable")
        self.assertEqual(self.resume(repeat["onboarding"]["ticket"], native=True)["state"],
                         "previously_verified")
        self.invoke.assert_not_called()

    def test_verification_only_stays_verification_only_after_resume(self):
        waiting = self.guide(verify=True)
        request = self.resume(waiting["onboarding"]["ticket"], native=True)
        self.assertEqual("native_task_required", request["state"])
        self.assertNotIn("purpose", json.loads((Path(request["work"]) / "request.json").read_bytes()))
        final = self.finish(request)
        self.assertTrue(final["codex_verified"])
        for result in (waiting, request, final):
            self.assertNotIn("dot", result)

    def test_retry_does_not_create_another_round_or_change_channels(self):
        waiting = self.guide(work=True)
        ticket = waiting["onboarding"]["ticket"]
        request = self.resume(ticket, native=True)
        self.status.return_value = (sys.executable, "ready")
        repeated = self.resume(ticket, native=True)
        self.assertNotEqual("dispatch_native", repeated["onboarding"]["action"])
        self.assertEqual(request["id"], connect.active(self.root))
        self.assertEqual([Path(request["work"]).parent], list((self.root / "links").iterdir()))
        self.invoke.assert_not_called()

    def test_wrong_ticket_never_starts_work(self):
        ticket = self.guide(work=True)["onboarding"]["ticket"]
        other = ("0" if ticket[0] != "0" else "1") + ticket[1:]
        with self.assertRaises(ValueError):
            self.resume(other, native=True)
        self.assert_no_issue()

    def test_replaced_and_modified_checkpoint_cannot_be_resumed(self):
        old = self.guide(work=True)["onboarding"]["ticket"]
        ticket = self.guide(verify=True)["onboarding"]["ticket"]
        with self.assertRaises(ValueError):
            self.resume(old, native=True)
        path = self.root / "onboarding.json"
        row = json.loads(path.read_bytes())
        path.write_bytes(bridge.encode(dict(row, intent="work")))
        with self.assertRaises(ValueError):
            self.resume(ticket, native=True)
        self.assert_no_issue()

    def test_stop_during_setup_blocks_resume(self):
        production.initialize(self.queue, confirmed_new=True)
        ticket = self.guide(work=True)["onboarding"]["ticket"]
        production.run(["--root", str(self.queue), "stop"])
        with self.assertRaises(ValueError):
            self.resume(ticket, native=True)
        self.assertTrue(production.probe(self.queue)["stopped"])
        self.assert_no_issue()

    def test_changed_queue_cannot_inherit_request(self):
        production.initialize(self.queue, confirmed_new=True)
        ticket = self.guide(work=True)["onboarding"]["ticket"]
        other = self.home / "second"
        production.initialize(other, confirmed_new=True)
        with patch.dict(os.environ, WENLV_PRODUCTION_ROOT=str(other)), self.assertRaises(ValueError):
            self.resume(ticket, native=True)
        self.assert_no_issue()


if __name__ == "__main__":
    unittest.main()
