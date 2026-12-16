"""Exercise file handoff in temporary directories. Only the Python reply runs externally."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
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


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def report(raw):
    return dict(bytes=len(raw), sha256=sha(raw))


class DiscoveryTests(unittest.TestCase):
    def test_prompt_and_paths_survive_non_utf8_pipes(self):
        data = dict(prompt=bridge.instruction(), work=str(SOURCE))
        for encoding in ("cp1252", "ascii", "utf-8"):
            with io.TextIOWrapper(io.BytesIO(), encoding=encoding) as stream:
                connect.emit(data, stream)
                stream.seek(0)
                self.assertEqual(data, json.load(stream))

    def test_empty_path_without_cli(self):
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, PATH=""):
            self.assertIsNone(bridge.find_codex())
            self.assertEqual(bridge.codex_status(), (None, "missing"))

    def test_trusted_client_reports_only_access_state(self):
        executable = str(Path(sys.executable).resolve())
        with patch.object(sys, "platform", "linux"), patch.object(shutil, "which", return_value=executable), \
                patch.object(bridge.subprocess, "run") as run:
            for code, output, state in ((0, b"Logged in using ChatGPT", "ready"),
                                        (1, b"Not logged in", "login_required"),
                                        (0, b"Logged in using an API key", "login_required"),
                                        (1, b"Status unavailable", "unavailable")):
                run.return_value = subprocess.CompletedProcess([], code, b"", output)
                self.assertEqual(bridge.codex_status(), (executable if state == "ready" else None, state))
            run.side_effect = subprocess.TimeoutExpired("codex", 20)
            self.assertEqual(bridge.codex_status(), (None, "unavailable"))

    def test_mac_bundle_without_cli_on_path(self):
        checked = []
        def unavailable(path, strict=False):
            checked.append(path)
            raise FileNotFoundError
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, PATH=""), \
                patch.object(Path, "resolve", unavailable):
            self.assertIsNone(bridge.find_codex())
        self.assertEqual(1, len(checked))
        self.assertTrue(checked[0].as_posix().endswith("CodexCLI.app/Contents/MacOS/codex"))


class BridgeTests(unittest.TestCase):
    def replace(self, change):
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "runtime"
        self.root.mkdir(mode=0o700)
        self.replace(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                WENLV_PRODUCTION_ROOT=str(self.home / "unused")))
        self.source = self.home / install.NAME
        for name in install.FILES:
            dest = self.source / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, dest)
        self.rehash(self.source)
        self.info = bridge.manifest(self.source)
        self.replace(patch.object(connect, "SOURCE", self.source))
        self.ready = self.replace(patch.object(connect, "readiness",
                                               return_value=dict(dependencies_ready=True)))
        self.probe = self.replace(patch.object(production, "probe",
                                              return_value=dict(initialized=False, stopped=None)))
        self.find = self.replace(patch.object(bridge, "find_codex",
                                             side_effect=AssertionError("unexpected CLI lookup")))
        self.replace(patch.object(bridge, "invoke", side_effect=AssertionError("unexpected task")))

    @staticmethod
    def rehash(source):
        rows = [sha((source / name).read_bytes()) + "  " + name for name in sorted(install.FILES)]
        (source / install.MANIFEST).write_bytes(("\n".join(rows) + "\n").encode())

    def issue(self, mode="native"):
        self.work, self.run_id = bridge.issue(self.root, self.source, mode)
        self.place = self.work.parent
        self.skill = self.work / install.NAME
        self.receipt = self.work / "receipt.json"

    def reply_command(self, work):
        cmd = [sys.executable, "-I", "-B", install.NAME + "/scripts/connect.py", "reply"]
        proc = subprocess.run(cmd, cwd=work, capture_output=True, timeout=30)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc

    def verify(self, result, **changes):
        fields = dict(run_id=self.run_id, task=self.id(), length=result["bytes"], digest=result["sha256"])
        return bridge.verify(self.root, self.source, **dict(fields, **changes))

    def action(self, action="start", **opts):
        if action == "start":
            opts = dict(dict(new_check=False, via="native"), **opts)
        args = SimpleNamespace(action=action, **opts)
        with connect.exclusive(self.root):
            return connect.connect(args, self.root, self.info)

    def test_real_python_reply_matches_independent_pin_and_manifest_once(self):
        self.issue()
        pin = self.place / "pin.json"
        request = self.work / "request.json"
        self.assertFalse(pin.samefile(request))
        self.assertEqual(pin.read_bytes(), request.read_bytes())
        self.assertFalse((self.work / "pin.json").exists())
        proc = self.reply_command(self.work)
        data = self.receipt.read_bytes()
        self.assertEqual(report(data), json.loads(proc.stdout))
        files = [self.source / name for name in install.FILES | {install.MANIFEST}]
        self.assertEqual(json.loads(data), dict(
            id=self.run_id, request_sha256=sha(pin.read_bytes()),
            manifest_sha256=sha((self.source / install.MANIFEST).read_bytes()),
            files=len(files), total_bytes=sum(p.stat().st_size for p in files)))
        with self.assertRaises(FileExistsError):
            bridge.reply(self.skill)
        result = self.verify(report(data))
        self.assertTrue(result["file_verified"])
        self.assertEqual(sha(self.id().encode()), result["task_ref_sha256"])
        saved = self.place / "verified.json"
        self.assertEqual(result, json.loads(saved.read_bytes()))
        with self.assertRaises(ValueError):
            self.verify(report(data))
        self.assertEqual(result, json.loads(saved.read_bytes()))

    def test_missing_or_damaged_files_cannot_be_confirmed(self):
        self.issue()
        result = bridge.reply(self.skill)
        for path in (self.receipt, self.work / "request.json", self.place / "pin.json",
                     self.skill / "SKILL.md", self.source / install.MANIFEST):
            original = path.read_bytes()
            with self.subTest(file=path):
                path.unlink()
                with self.assertRaises((ValueError, FileNotFoundError)):
                    self.verify(result)
                path.write_bytes(original + b"!")
                with self.assertRaises(ValueError):
                    self.verify(result)
                path.write_bytes(original)
        self.assertFalse((self.place / "verified.json").exists())

    def test_modified_request_cannot_replace_private_pin(self):
        self.issue()
        path = self.work / "request.json"
        data = json.loads(path.read_bytes())
        data["mode"] = "cli"
        path.write_bytes(bridge.encode(data))
        result = bridge.reply(self.skill)
        with self.assertRaises(ValueError):
            self.verify(result)
        self.assertFalse((self.place / "verified.json").exists())

    def test_stale_receipt_and_rehashed_wrong_contents_rejected(self):
        self.issue()
        previous = bridge.reply(self.skill)
        data = self.receipt.read_bytes()
        self.issue()
        self.receipt.write_bytes(data)
        with self.assertRaises(ValueError):
            self.verify(previous)
        changed = bridge.encode(dict(json.loads(data), id=self.run_id))
        self.receipt.write_bytes(changed)
        with self.assertRaises(ValueError):
            self.verify(report(changed))
        self.assertFalse((self.place / "verified.json").exists())

    def test_rehashed_skill_copy_must_still_match_issued_version(self):
        self.issue()
        result = bridge.reply(self.skill)
        doc = self.skill / "SKILL.md"
        doc.write_bytes(doc.read_bytes() + b"\n")
        self.rehash(self.skill)
        self.assertNotEqual(bridge.manifest(self.skill), self.info)
        with self.assertRaises(ValueError):
            self.verify(result)

    @unittest.skipIf(os.name == "nt", "Creating links can require additional privileges")
    def test_linked_receipt_rejected_even_when_bytes_match(self):
        self.issue()
        result = bridge.reply(self.skill)
        actual = self.receipt.rename(self.home / self.receipt.name)
        self.receipt.symlink_to(actual)
        with self.assertRaises(ValueError):
            self.verify(result)
        self.receipt.unlink()
        os.link(actual, self.receipt)
        with self.assertRaises(ValueError):
            self.verify(result)
        self.assertFalse((self.place / "verified.json").exists())

    def test_invalid_task_mode_length_and_digest(self):
        self.issue()
        result = bridge.reply(self.skill)
        for change in (dict(task="  "), dict(task=self.id()+"\n"), dict(task=None),
                       dict(mode="cli"), dict(run_id="../"), dict(length=True),
                       dict(length=result["bytes"]+1), dict(digest=result["sha256"][:-1]),
                       dict(digest=sha((self.place / "pin.json").read_bytes()))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(result, **change)
        self.assertFalse((self.place / "verified.json").exists())

    def test_future_or_expired_challenge_cannot_reply_or_verify(self):
        self.issue()
        start = json.loads((self.place / "pin.json").read_bytes())["time"]
        for now in (start - 1, start + bridge.TTL):
            with patch.object(bridge.time, "time", return_value=now), self.assertRaises(ValueError):
                bridge.reply(self.skill)
        self.assertFalse(self.receipt.exists())
        result = bridge.reply(self.skill)
        with patch.object(bridge.time, "time", return_value=start + bridge.TTL):
            self.assertEqual("expired", connect.pending(self.root, self.run_id)["state"])
            with self.assertRaises(ValueError):
                self.verify(result)

    def test_events_require_one_completed_command_with_actual_output(self):
        self.issue("cli")
        proc = self.reply_command(self.work)
        stdout = proc.stdout.decode()
        start = dict(type="thread.started", thread_id=self.id())
        done = dict(type="turn.completed")
        line = "python3 " + " ".join(proc.args[1:])
        command = dict(type="command_execution", command=line,
                       exit_code=proc.returncode, aggregated_output=stdout)

        def event(**changes):
            return dict(type="item.completed", item=dict(command, **changes))

        def read(*events):
            return bridge.read_events(b"\n".join(json.dumps(e).encode() for e in events))

        self.assertEqual((self.id(), json.loads(stdout)), read(start, event(), done))
        wrapped = event(command="/bin/zsh -lc '" + line + "'")
        self.assertEqual((self.id(), json.loads(stdout)), read(start, wrapped, done))
        message = dict(type="item.completed", item=dict(type="agent_message", text=stdout))
        for events in ((None,), ([],), (start, event(command=None), done),
                       (start, event(exit_code=False), done), (start, event(aggregated_output=None), done),
                       (start, message, done), (start, event(aggregated_output=""), message, done),
                       (start, event(command="python3 -V"), done), (start, event(exit_code=1), done),
                       (start, event(command="echo " + line), done),
                       (start, event(command="/bin/zsh -lc 'echo " + line + "'"), done),
                       (start, event(command=line + " && echo success"), done),
                       (event(), start, done), (start, done, event()),
                       (start, event(), event(), done), (start, event(aggregated_output=stdout*2), done),
                       (start, event(), dict(type="turn.failed")), (event(), done),
                       (start, start, event(), done), (start, event())):
            with self.subTest(events=events), self.assertRaises(ValueError):
                read(*events)

    def test_native_round_reentry_and_confirmation(self):
        first = self.action()
        self.assertEqual("native_task_required", first["state"])
        self.assertFalse(first["codex_verified"])
        self.assertFalse(first["file_exists"])
        self.assertEqual(first["id"], self.action(via="auto")["id"])
        work = Path(first["work"])
        reply = json.loads(self.reply_command(work).stdout)
        again = self.action()
        self.assertEqual(first["id"], again["id"])
        self.assertEqual("check_previous_task", again["state"])
        self.assertEqual([work.parent], list((self.root / "links").iterdir()))
        with self.assertRaises(ValueError):
            self.action("finish", id=first["id"][:-1], task_ref=self.id(), **reply)
        self.assertFalse((work.parent / "verified.json").exists())
        args = dict(id=first["id"], task_ref=self.id(), **reply)
        final = self.action("finish", **args)
        self.assertTrue(final["codex_verified"])
        self.assertTrue(final["ready"])
        with self.assertRaises(ValueError):
            self.action("finish", **args)
        self.assertEqual("previously_verified", self.action()["state"])
        status = self.action("status")
        self.assertTrue(status["last_check"]["same_version"])
        self.assertFalse(status["codex_verified"])
        self.assertNotEqual(first["id"], self.action(new_check=True)["id"])

    def test_missing_dependencies_prevent_task_and_resume_after_install(self):
        self.ready.return_value = dict(dependencies_ready=False)
        result = self.action(via="auto")
        self.assertEqual("missing_dependencies", result["state"])
        self.find.assert_not_called()
        self.assertIsNone(connect.active(self.root))
        self.assertFalse((self.root / "links").exists())
        self.ready.return_value = dict(dependencies_ready=True)
        self.assertEqual("native_task_required", self.action()["state"])

    def test_missing_dependencies_preserve_receipt_for_finish(self):
        first = self.action()
        reply = bridge.reply(Path(first["work"]) / install.NAME)
        self.ready.return_value = dict(dependencies_ready=False)
        result = self.action("finish", id=first["id"], task_ref=self.id(), **reply)
        self.assertFalse(result["codex_verified"])
        self.assertFalse(result["ready"])
        self.assertEqual("missing_dependencies", result["state"])
        self.assertFalse((Path(first["work"]).parent / "verified.json").exists())
        self.ready.return_value = dict(dependencies_ready=True)
        self.assertEqual("dependencies_ready", self.action("setup")["state"])
        retry = self.action("finish", id=first["id"], task_ref=self.id(), **reply)
        self.assertTrue(retry["ready"])
        self.assertEqual("verified", retry["state"])
        self.assertEqual(first["id"], retry["receipt"]["id"])
        self.assertEqual(1, len(list((self.root / "links").iterdir())))

    def test_work_continues_on_native_finish_without_granting_submission(self):
        start = self.action(work=True)
        self.assertEqual("screen_only", start["dot"]["action"])
        self.assertEqual("native_task_required", start["state"])
        work = Path(start["work"])
        pin = json.loads((work.parent / "pin.json").read_bytes())
        self.assertEqual("find_and_make_once", pin["purpose"])
        reply = json.loads(self.reply_command(work).stdout)
        finish = self.action("finish", id=start["id"], task_ref=self.id(), **reply)
        self.assertTrue(finish["ready"])
        self.assertEqual("screen_and_dispatch", finish["dot"]["action"])
        self.assertFalse(finish["dot"]["grants_outbound"])
        self.assertFalse(finish["dot"]["grants_schedule"])
        self.assertNotIn("dot", self.action("status"))
        self.assertNotIn("dot", self.action("setup"))
        prior = self.action(work=True)
        self.assertEqual("check_existing", prior["dot"]["action"])
        self.assertTrue(prior["same_version"])
        self.assertFalse(prior["ready"])
        self.assertEqual(1, len(list((self.root / "links").iterdir())))
        self.assertFalse((self.home / "unused").exists())

    def test_verification_only_does_not_inherit_work(self):
        start = self.action()
        self.assertNotIn("dot", start)
        self.assertNotIn("purpose", json.loads((Path(start["work"])/"request.json").read_bytes()))
        reply = json.loads(self.reply_command(Path(start["work"])).stdout)
        finish = self.action("finish", id=start["id"], task_ref=self.id(), **reply)
        self.assertNotIn("dot", finish)
        self.assertTrue(finish["ready"])

    def test_work_waits_for_tools_and_checks_original_orders(self):
        self.ready.return_value = dict(dependencies_ready=False)
        blocked = self.action(work=True)
        self.assertEqual("screen_only", blocked["dot"]["action"])
        self.assertIsNone(connect.active(self.root))
        self.ready.return_value = dict(dependencies_ready=True)
        start = self.action(work=True)
        self.probe.return_value = dict(initialized=True, in_flight=True, stopped=False)
        reply = json.loads(self.reply_command(Path(start["work"])).stdout)
        result = self.action("finish", id=start["id"], task_ref=self.id(), **reply)
        self.assertEqual("review_existing", result["dot"]["action"])

    def test_work_flag_cannot_bypass_stop(self):
        self.probe.return_value = dict(stopped=True)
        with self.assertRaisesRegex(ValueError, "停止"):
            self.action(work=True)
        self.assertIsNone(connect.active(self.root))

    def test_work_purpose_cannot_be_added_to_issued_request(self):
        start = self.action()
        work = Path(start["work"])
        request = work / "request.json"
        request.write_bytes(bridge.encode(dict(json.loads(request.read_bytes()), purpose="find_and_make_once")))
        reply = json.loads(self.reply_command(work).stdout)
        with self.assertRaises(ValueError):
            self.action("finish", id=start["id"], task_ref=self.id(), **reply)
        self.assertFalse((work.parent / "verified.json").exists())

    def test_pending_cli_is_not_invoked_again(self):
        self.issue("cli")
        connect.select(self.root, self.run_id)
        pending = self.action(via="cli")
        self.assertEqual("check_previous_task", pending["state"])
        self.assertEqual(self.run_id, pending["id"])
        self.find.assert_not_called()

    def test_start_exclusion_and_cleanup(self):
        with connect.exclusive(self.root):
            with self.assertRaises(ValueError):
                self.action()
            self.assertIsNone(connect.active(self.root))
        self.assertEqual(self.action()["id"], connect.active(self.root))

    def test_stopped_queue_blocks_start_and_stop_before_finish_preserves_pending(self):
        self.probe.return_value = dict(stopped=True)
        with self.assertRaisesRegex(ValueError, "停止"):
            self.action()
        self.ready.assert_not_called()
        self.assertIsNone(connect.active(self.root))
        self.probe.return_value = dict(stopped=False)
        first = self.action()
        work = Path(first["work"])
        result = bridge.reply(work / install.NAME)
        self.probe.side_effect = [dict(stopped=False), dict(stopped=True)]
        with self.assertRaisesRegex(ValueError, "停止"):
            self.action("finish", id=first["id"], task_ref=self.id(), **result)
        self.assertFalse((work.parent / "verified.json").exists())
        self.assertEqual(first["id"], connect.active(self.root))

    def test_queue_identity_changed_mid_start_fails_before_issuing(self):
        self.probe.side_effect = [dict(stopped=False, local_db_id=sha(p.read_bytes()))
                                  for p in (self.source / install.MANIFEST, self.source / "SKILL.md")]
        with self.assertRaisesRegex(ValueError, "制作库"):
            self.action()
        self.assertIsNone(connect.active(self.root))
        self.assertFalse((self.root / "links").exists())


if __name__ == "__main__":
    unittest.main()
