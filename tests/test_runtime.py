"""Check private state transitions only. No scheduler, contest data, or message transport."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "wenlv-h5-contests" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS)] + sys.path), patch.object(sys, "dont_write_bytecode", True):
    import runtime

CHECKS = ("--continuous", "--owner-verified", "--history-checked")
BEIJING = timezone(timedelta(hours=8))


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "运行"
        self.account = digest(str(self.root))
        self.args = ["--home", str(self.home), "--account-sha256", self.account]
        self.now = datetime.now(BEIJING).replace(hour=15, minute=0, second=0, microsecond=0)
        self.schedules = {
            "main": dict(enabled=True, automation_id="main", times=["08:00", "16:00:00"],
                         next_run_at=(self.now + timedelta(hours=1)).astimezone(timezone.utc).isoformat()),
            "patrol": dict(enabled=True, automation_id="patrol", interval_minutes=30),
            "daily": dict(enabled=True, automation_id="daily", times=["20:00"],
                          next_run_at=(self.now + timedelta(hours=5)).isoformat()),
        }

    def call(self, *argv, prefix=None):
        return runtime.run([*(prefix or self.args), *argv], now=self.now)

    def init(self):
        self.assertFalse(self.call("init", "--confirmed-new")["send_once"])

    def event(self, kind, **fields):
        self.now += timedelta(seconds=1)
        body = dict(kind=kind, at=self.now.isoformat(), **fields)
        body["source_sha256"] = digest(json.dumps(body, sort_keys=True))
        return body

    def write_event(self, event):
        path = self.root / "event.json"
        path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
        return str(path)

    def observe_args(self, event, *flags, control="running", checks=CHECKS):
        return ("observe", self.write_event(event), *checks, "--control", control, *flags)

    def observe(self, event, *flags, **options):
        return self.call(*self.observe_args(event, *flags, **options))

    def claim(self, event, *flags):
        result = self.observe(event, *flags)
        self.assertTrue(result["send_once"])
        self.assertFalse(result["reply_only"])
        self.assertTrue(result["key"])
        self.assertTrue(result["message"].strip())
        for private in (str(self.root), self.account, event["source_sha256"]):
            self.assertNotIn(private, result["message"])
        return result

    def record(self, result):
        args = ("record", result["key"], "--message-sha256", digest(result["key"] + result["message"]))
        self.assertFalse(self.call(*args)["send_once"])
        return args

    def start(self):
        self.init()
        result = self.claim(self.event("started", schedules=self.schedules))
        self.record(result)
        return result

    def blocked(self, scope="production", reason="offline", action=True, **extra):
        return self.event("blocked", scope=scope, reason=reason, action_required=action, **extra)

    def test_private_binding_and_read_only_status(self):
        self.assertFalse(self.call("status")["initialized"])
        self.assertFalse(self.home.exists())
        self.init()
        with self.assertRaises(ValueError):
            self.call("init", "--confirmed-new")
        files = {p: p.read_bytes() for p in self.home.iterdir()}
        self.assertTrue(files)
        if hasattr(os, "getuid"):
            for path in (self.home, *files):
                self.assertFalse(path.stat().st_mode & 0o077)
        other = [*self.args[:-1], digest(self.id())]
        event = self.event("started", schedules=self.schedules)
        for args in (("status",), self.observe_args(event)):
            with self.assertRaises(ValueError):
                self.call(*args, prefix=other)
        self.assertFalse(self.call("status")["send_once"])
        self.assertEqual(files, {p: p.read_bytes() for p in self.home.iterdir()})
        claim = self.claim(event)
        with self.assertRaises(ValueError):
            self.call("record", claim["key"], "--message-sha256", digest(claim["message"]), prefix=other)
        self.record(claim)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX permissions")
    def test_no_shared_or_linked_storage(self):
        self.home.mkdir(mode=0o700)
        self.home.chmod(0o755)
        with self.assertRaises(ValueError):
            self.init()
        self.home.chmod(0o700)
        link = self.root / "link"
        link.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.call("init", "--confirmed-new", prefix=["--home", str(link), *self.args[2:]])
        self.assertFalse(list(self.home.iterdir()))

    def test_start_requires_authorization_and_verified_future_schedule(self):
        self.init()
        event = self.event("started", schedules=self.schedules)
        for missing in CHECKS:
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                self.observe(event, checks=tuple(c for c in CHECKS if c != missing))
        for bad in ({}, {"main": {}}):
            with self.assertRaises(ValueError):
                self.observe(dict(event, schedules=bad))
        for field, value in (("enabled", False), ("automation_id", ""), ("times", ["25:00"]),
                             ("next_run_at", self.now.isoformat()),
                             ("next_run_at", self.now.replace(tzinfo=None).isoformat())):
            main = {**self.schedules["main"], field: value}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.observe(dict(event, schedules={"main": main}))
        result = self.claim(event)
        for text in ("北京时间", "16:00", "20:00", "30", "停止文旅赛事自动化"):
            self.assertIn(text, result["message"])

    def test_unknown_outcome_and_confirmed_message_are_never_reissued(self):
        self.init()
        event = self.event("started", schedules=self.schedules)
        claim = self.claim(event)
        self.assertEqual(self.call("status")["unknown"], [claim["key"]])
        self.assertFalse(self.observe(event)["send_once"])
        self.assertFalse(self.observe(self.event("started", schedules=self.schedules))["send_once"])
        args = self.record(claim)
        self.assertFalse(self.call("status")["unknown"])
        self.assertFalse(self.call(*args)["send_once"])
        with self.assertRaises(ValueError):
            self.call(*args[:-1], digest(self.id()))
        self.assertFalse(self.observe(self.event("started", schedules=self.schedules))["send_once"])

    def test_concurrent_observers_obtain_only_one_claim(self):
        self.start()
        args = self.observe_args(self.blocked())
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.call(*args), range(12)))
        self.assertEqual(sum(result["send_once"] for result in results), 1)
        self.assertFalse(self.observe(self.blocked())["send_once"])

    def test_existing_notice_and_automatic_retry_are_quiet(self):
        self.start()
        self.assertFalse(self.observe(self.blocked(action=False))["send_once"])
        self.assertFalse(self.observe(self.blocked(), "--already-notified")["send_once"])
        self.assertFalse(self.observe(self.blocked())["send_once"])

    def test_upgrade_baseline_does_not_announce_a_new_start(self):
        self.init()
        with self.assertRaises(ValueError):
            self.observe(self.blocked())
        schedules = {"main": self.schedules["main"]}
        result = self.observe(self.event("started", schedules=schedules), "--already-notified")
        self.assertFalse(result["send_once"])
        self.assertFalse(result["message"])
        self.assertEqual(self.call("status")["state"], "active")
        self.assertFalse(self.observe(self.event("started", schedules=schedules))["send_once"])
        with self.assertRaises(ValueError):
            self.observe(self.blocked("daily", "task_disabled"))
        self.claim(self.blocked("main", "task_disabled"))

    def test_no_claim_for_incomplete_or_unverified_observations(self):
        self.start()
        event = self.blocked()
        for field, value in (("scope", "case:one"), ("scope", ""), ("reason", ""),
                             ("action_required", "false"), ("source_sha256", self.id()),
                             ("at", (self.now + timedelta(hours=1)).isoformat())):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.observe({**event, field: value})
        with self.assertRaises(ValueError):
            self.observe(event, control="stopped")
        self.record(self.claim(event))

    def test_action_required_after_automatic_retry_is_not_suppressed(self):
        self.start()
        self.assertFalse(self.observe(self.blocked(reason="quota", action=False))["send_once"])
        self.record(self.claim(self.blocked(reason="quota")))
        self.assertFalse(self.observe(self.blocked(reason="quota"))["send_once"])

    def test_silent_changes_preserve_notified_reasons_until_recovery(self):
        self.start()
        self.record(self.claim(self.blocked()))
        self.assertFalse(self.observe(self.blocked(reason="failure", action=False))["send_once"])
        self.assertFalse(self.observe(self.blocked())["send_once"])
        self.assertFalse(self.observe(self.blocked(reason="failure", action=False))["send_once"])
        self.record(self.claim(self.event("recovered", scope="production", continued=True)))
        self.record(self.claim(self.blocked()))
        self.assertFalse(self.observe(self.blocked("main", "task_disabled", False))["send_once"])
        self.claim(self.blocked("main", "task_disabled"))

    def test_previous_stop_snapshot_does_not_override_verified_resume(self):
        self.start()
        self.observe(self.event("stopped", stop_verified=True), control="stopped")
        stopped_at = self.now.isoformat()
        kept = {k: v for k, v in self.schedules.items() if k != "daily"}
        restored = self.event("resumed", schedules=kept, continued=True)
        with self.assertRaises(ValueError):
            self.observe(restored, "--resume-authorized")
        claim = self.claim(restored, "--resume-authorized", "--closed-role", "daily")
        self.assertNotIn("晚报", claim["message"])
        old = self.write_event(dict(observed_at=stopped_at, stopped=True))
        self.assertEqual("unknown", self.call("watch", old)["state"])
        with self.assertRaises(ValueError):
            self.observe(self.blocked("daily", "task_disabled"))

    def test_case_and_global_recovery_are_independent(self):
        self.start()
        scope = "case:" + self.account[:12]
        label = Path(__file__).stem
        case = self.claim(self.blocked(scope, "signature", label=label))
        self.assertIn(label, case["message"])
        self.record(case)
        self.record(self.claim(self.blocked("global", "access")))
        self.record(self.claim(self.event("recovered", scope="global", continued=True)))
        self.assertFalse(self.observe(self.blocked(scope, "signature", label=label))["send_once"])
        self.record(self.claim(self.event("recovered", scope=scope, continued=True)))
        again = self.claim(self.blocked(scope, "signature", label=label))
        self.assertNotEqual(case["key"], again["key"])

    def test_recovery_needs_new_evidence_and_actual_continuation(self):
        self.start()
        blocked = self.blocked()
        self.record(self.claim(blocked))
        recovery = self.event("recovered", scope="production", continued=True)
        for field, value in (("continued", False), ("source_sha256", blocked["source_sha256"]),
                             ("at", self.now.replace(tzinfo=None).isoformat()),
                             ("at", (self.now - timedelta(minutes=1)).isoformat())):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.observe({**recovery, field: value})
        self.record(self.claim(recovery))
        self.assertFalse(self.observe(recovery)["send_once"])
        self.assertFalse(self.observe(blocked)["send_once"])
        with self.assertRaises(ValueError):
            self.observe(dict(blocked, source_sha256=digest(self.id())))
        self.assertFalse(self.call("status")["blocked"])

    def test_conflicting_evidence_and_sensitive_details_are_rejected(self):
        self.start()
        event = self.blocked()
        for fields in (dict(detail="验证码"), dict(url="https://localhost/?token"),
                       dict(reset_at=(self.now + timedelta(hours=1)).isoformat()),
                       dict(retry_at=self.now.isoformat())):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.observe(dict(event, **fields))
        self.record(self.claim(event))
        with self.assertRaises(ValueError):
            self.observe(dict(event, reason="quota"))
        self.assertEqual(self.call("status")["blocked"][0]["reason"], "offline")

    def test_retry_and_quota_reset_are_given_in_beijing_time(self):
        self.start()
        utc = self.now.astimezone(timezone.utc)
        result = self.claim(self.blocked(reason="quota", retry_at=(utc + timedelta(minutes=15)).isoformat(),
                                         reset_at=(utc + timedelta(hours=2)).isoformat()))
        for text in ("北京时间", "15:15", "17:00", "额度"):
            self.assertIn(text, result["message"])

    def test_watch_reads_only_current_bound_tasks_and_does_not_claim(self):
        self.start()
        self.now += timedelta(minutes=3)
        before = {p: p.read_bytes() for p in self.home.iterdir()}
        schedules = dict(self.schedules, daily=dict(self.schedules["daily"], enabled=False))
        failure = dict(automation="main", state="FAILED", started=(self.now - timedelta(minutes=2)).isoformat(),
                       finished=(self.now - timedelta(minutes=1)).isoformat())
        snapshot = dict(stopped=False, observed_at=self.now.isoformat(), schedules=schedules,
                        provider_evidence_not_inferred_from_schedule=True, collected_runs=[failure])
        result = self.call("watch", self.write_event(snapshot))
        self.assertFalse(result["send_once"])
        self.assertEqual(result["state"], "review")
        self.assertCountEqual(result["checks"], [dict(scope="main", reason="failure"),
                                                 dict(scope="daily", reason="task_disabled")])
        prior = dict(failure, started=(self.now - timedelta(minutes=5)).isoformat(),
                     finished=(self.now - timedelta(minutes=4)).isoformat())
        result = self.call("watch", self.write_event(dict(snapshot, collected_runs=[prior])))
        self.assertEqual(result["checks"], [dict(scope="daily", reason="task_disabled")])
        wrong = dict(schedules, main=dict(schedules["main"], automation_id="other", enabled=False))
        result = self.call("watch", self.write_event(dict(snapshot, schedules=wrong)))
        self.assertEqual(result["checks"], [dict(scope="daily", reason="task_disabled")])
        self.assertIn("main", result["unverified"])
        for changes in (dict(provider_evidence_not_inferred_from_schedule=False),
                        dict(observed_at=(self.now - timedelta(hours=2)).isoformat())):
            result = self.call("watch", self.write_event(dict(snapshot, **changes)))
            self.assertFalse(result["send_once"])
            self.assertFalse(result["checks"])
            self.assertEqual(result["state"], "unknown")
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.iterdir()})
        self.observe(self.event("stopped", stop_verified=True), control="stopped")
        result = self.call("watch", self.write_event(snapshot))
        self.assertEqual(result["state"], "stopped")
        self.assertFalse(result["checks"])
        self.assertFalse(result["send_once"])

    def test_watch_requires_a_verified_elapsed_window_to_flag_missing_heartbeat(self):
        self.start()
        self.now += timedelta(minutes=30)
        since = (self.now - timedelta(minutes=20)).isoformat()
        due = (self.now - timedelta(minutes=5)).isoformat()
        later = (self.now + timedelta(minutes=5)).isoformat()

        def inspect(window, runs=()):
            schedules = dict(self.schedules, main=dict(self.schedules["main"], **window))
            snapshot = dict(stopped=False, observed_at=self.now.isoformat(), schedules=schedules,
                            provider_evidence_not_inferred_from_schedule=True, collected_runs=runs)
            result = self.call("watch", self.write_event(snapshot))
            self.assertFalse(result["send_once"])
            return result["checks"]

        for window in ({}, dict(expected_by=due), dict(expected_since=due, expected_by=since),
                       dict(expected_since=since, expected_by=later)):
            with self.subTest(window=window):
                self.assertFalse(inspect(window))
        elapsed = dict(expected_since=since, expected_by=due)
        self.assertEqual(inspect(elapsed), [dict(scope="main", reason="heartbeat_missing")])
        self.assertFalse(inspect(elapsed, [dict(automation="main", state="DONE", started=since, finished=due)]))
        earlier = (self.now - timedelta(minutes=25)).isoformat()
        late = dict(automation="main", state="DONE", started=since, finished=due, scheduled_for=earlier)
        self.assertEqual(inspect(elapsed, [late]), [dict(scope="main", reason="heartbeat_missing")])
        self.assertFalse(inspect(elapsed, [late, dict(late, state="FAILED")]))
        self.assertEqual(self.call("status")["state"], "active")

    def test_stopping_is_reply_only_and_restart_needs_explicit_authorization(self):
        self.start()
        stop = self.event("stopped", stop_verified=True)
        with self.assertRaises(ValueError):
            self.observe(stop)
        with self.assertRaises(ValueError):
            self.observe(dict(stop, stop_verified=False), control="stopped")
        result = self.observe(stop, control="stopped")
        self.assertFalse(result["send_once"])
        self.assertTrue(result["reply_only"])
        self.assertTrue(result["message"])
        self.assertFalse(self.observe(stop, control="stopped")["reply_only"])
        for event in (self.blocked(), self.event("started", schedules=self.schedules)):
            with self.assertRaises(ValueError):
                self.observe(event)
        resume = self.event("resumed", schedules=self.schedules, continued=True)
        with self.assertRaises(ValueError):
            self.observe(resume)
        with self.assertRaises(ValueError):
            self.observe(dict(resume, continued=False), "--resume-authorized")
        replaced = dict(self.schedules, main=dict(self.schedules["main"], automation_id="other"))
        with self.assertRaises(ValueError):
            self.observe(dict(resume, schedules=replaced), "--resume-authorized")
        self.record(self.claim(resume, "--resume-authorized"))
        self.claim(self.blocked())


if __name__ == "__main__":
    unittest.main()
