"""Exercise the actual SQLite ledger with local source files in a temporary directory."""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "wenlv-h5-contests/scripts"
with patch.object(sys, "path", [str(SCRIPTS), str(TESTS)] + sys.path):
    import ledger
    import production
    import delivery
    import test_production


class LedgerFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.account = production.digest(self.home.name.encode())
        self.save("binding", dict(owner_id=str(uuid.uuid4()), account_sha256=self.account)).chmod(0o600)
        (self.home / "ledger.sqlite3").touch(mode=0o600)
        self.key = test_production.SCRIPT.name
        self.go("add", "--title", self.key)
        self.lease = self.go("claim")["lease"]
        self.stage = "submission"
        self.source = self.id()

    def save(self, stem, content):
        path = self.home / (stem + ".json")
        path.write_bytes(production.encoded(content))
        return path

    def go(self, command, *args, key=True):
        argv = ["--home", str(self.home), "--account-sha256", self.account, command]
        if key:
            argv.extend(["--key", self.key])
        return ledger.run(ledger.cli(argv + list(args)))

    def stage_state(self):
        return self.go("status")["projects"][0]["stages"][0]

    def freeze(self, actions=("deploy", "publish"), device=False, email=False):
        # Independently run the source-copy check and bind its actual artifact.
        case = test_production.ProductionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.initialize()
        handoff = case.deliver_source_copy()
        pin = handoff["delivery_sha256"]
        case.go("accept", case.job, pin)
        pack = delivery.export(case.root, case.job, pin)
        checked = delivery.validate(pack, self.key, pin, 1)
        sha = production.digest(case.asset.read_bytes())
        self.assertEqual(sha, production.digest(test_production.SCRIPT.read_bytes()))
        target = case.request_data["rules_url"]
        self.target = "@".join(("local", "example.invalid")) if email else target
        fields = dict(order=case.job, version=1, delivery_sha256=pin, threshold=checked["threshold"],
                      score=checked["total"])
        if actions is not None:
            evidence = self.save("check", dict(game_sha256=sha, complete=True))
            accepted = self.save("accepted", dict(
                order_id=case.job, version_accepted=1, delivery_sha256=pin,
                acceptance_report_sha256=production.digest(evidence.read_bytes()),
                production_status="accepted", acceptance_status="accepted",
                independent_acceptance=dict(reason=evidence.name, score=sum(production.LIMITS.values()),
                                            scores=production.LIMITS)))
            fields.update(delivery.acceptance_fields(checked, accepted, evidence))
            fields.update(actions=list(actions), device_required=device)
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
        checks = ("eligible", "format", "truthful", "rights", "personal_data", "signing", "ai_disclosure")
        record = dict(key=self.key, stage=self.stage, channel="email" if email else "web",
                      rules_url=target, deadline=expires.isoformat(), target=self.target,
                      files={self.key: sha}, required=[self.key], basis=case.request_data["requirements"],
                      checks=dict.fromkeys(checks, True), production_files={self.key: self.key},
                      playthrough=case.asset.name, work=self.key, **fields)
        self.freeze_args = ["--lease", self.lease, "--stage", self.stage, "--channel", record["channel"],
                            "--target", self.target, "--review", str(self.save("review", record)),
                            "--file", str(case.asset), "--delivery", str(self.save("pack", pack))]
        self.digest = self.go("freeze", *self.freeze_args)["digest"]

    def approve(self, approval=None):
        return self.go("authorize", "--stage", self.stage, "--digest", self.digest,
                       "--approval", approval or self.id())

    def action_args(self, action):
        args = ["--stage", self.stage, "--digest", self.digest, "--lease", self.lease]
        return args + (["--action", action] if action else [])

    def session(self, action, **fields):
        data = dict(seen_at=int(time.time()), target=self.target, account_matches=True,
                    original_verified=True, history_clear=True, source_ref=self.digest)
        data.update(fields)
        return self.go("session", *self.action_args(action), "--evidence", str(self.save("session", data)))

    def begin(self, action):
        return self.go("begin", *self.action_args(action))["attempt"]

    def observe(self, attempt, result, source=None):
        return self.go("reconcile", "--stage", self.stage, "--attempt", attempt, "--result", result,
                       "--source", source or self.source, "--evidence", str(self.home / "review.json"))

    def deploy(self, *args):
        self.freeze(*args)
        self.approve()
        self.session("deploy")
        return self.begin("deploy")

    def test_restart_and_out_of_order_proofs(self):
        first = self.deploy()
        self.observe(first, "under_review")
        with self.assertRaises(ValueError):
            self.session("publish")
        self.observe(first, "approved")
        self.observe(first, "submitted")
        self.go("release", "--lease", self.lease)
        self.lease = self.go("claim")["lease"]
        self.assertEqual("publish", self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.begin("publish")
        self.session("publish")
        last = self.begin("publish")
        self.assertNotEqual(first, last)
        self.observe(last, "unknown")
        self.assertIsNone(self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.begin("publish")
        self.observe(last, "published")
        before = self.go("status")
        self.assertTrue(self.observe(last, "published")["duplicate"])
        self.assertEqual(before, self.go("status"))
        self.observe(first, "deployed")
        self.observe(last, "unknown")
        state = self.stage_state()
        self.assertEqual("published", state["result"])
        self.assertEqual("submitted", state["actions"][0]["result"])
        self.assertNotIn("received", state["milestones"])
        self.assertEqual(self.source, state["source"])
        self.assertIsNone(state["next_action"])
        self.observe(first, "received")
        self.assertIn("received", self.stage_state()["milestones"])

    def test_plan_cannot_be_reopened_or_skip_a_step(self):
        first = self.deploy()
        with self.assertRaises(ValueError):
            self.go("freeze", *self.freeze_args)
        with self.assertRaises(ValueError):
            self.begin("deploy")
        self.observe(first, "deployed")
        with self.assertRaises(ValueError):
            self.session("publish")
        with self.assertRaises(ValueError):
            self.observe(first, "approved", self.key)
        with self.assertRaises(ValueError):
            self.observe(self.key, "approved")
        self.observe(first, "approved")
        with self.assertRaises(ValueError):
            self.begin("publish")  # A deploy session does not authorize publication.
        self.observe(first, "rejected")
        self.assertIsNone(self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.session("publish")

    def test_auto_registration_is_not_resubmitted(self):
        first = self.deploy(("deploy", "submit", "publish"))
        self.observe(first, "approved")
        self.observe(first, "entry_registered")
        self.assertIsNone(self.stage_state()["next_action"])
        self.observe(first, "submitted")
        self.assertEqual("publish", self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.session("submit")

    def test_independent_registration_after_deploy(self):
        first = self.deploy(("deploy", "submit", "publish"))
        self.observe(first, "deployed")
        self.session("submit")
        second = self.begin("submit")
        self.observe(second, "approved")
        self.assertIsNone(self.stage_state()["next_action"])
        self.observe(second, "submitted")
        self.assertEqual("publish", self.stage_state()["next_action"])

    def test_old_attempt_does_not_clear_submission_timeout(self):
        first = self.deploy(("deploy", "submit", "publish"))
        self.observe(first, "deployed")
        self.session("submit")
        second = self.begin("submit")
        self.observe(second, "unknown")
        self.observe(first, "approved")
        self.observe(first, "submitted")
        self.assertIsNone(self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.session("publish")
        self.observe(second, "submitted")
        self.assertEqual("publish", self.stage_state()["next_action"])
        self.session("publish")
        last = self.begin("publish")
        self.observe(last, "published")
        for step in ("deploy", "submit", "publish"):
            with self.assertRaises(ValueError):
                self.session(step)

    def test_old_attempt_does_not_clear_publication_timeout(self):
        first = self.deploy(("deploy", "publish", "submit"))
        self.observe(first, "approved")
        self.session("publish")
        second = self.begin("publish")
        self.observe(first, "published")
        self.assertIsNone(self.stage_state()["next_action"])
        self.assertEqual("unknown", self.stage_state()["actions"][1]["result"])
        with self.assertRaises(ValueError):
            self.session("submit")
        self.observe(second, "published")
        self.assertEqual("submit", self.stage_state()["next_action"])
        self.observe(second, "submitted")
        self.assertIsNone(self.stage_state()["next_action"])
        with self.assertRaises(ValueError):
            self.session("submit")

    def test_tampered_review_blocks_publication_without_losing_attempt(self):
        attempt = self.deploy()
        saved = self.observe(attempt, "approved")["evidence"]
        self.session("publish")
        path = Path(saved["path"])
        path.chmod(0o600)
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "材料已变动"):
            self.begin("publish")
        self.assertEqual(attempt, self.stage_state()["attempt"])

    def test_stop_releases_only_unused_authority(self):
        first = self.deploy()
        self.go("stop")
        self.go("stop", key=False)
        self.observe(first, "approved")
        self.assertIsNone(self.stage_state()["next_action"])
        self.go("resume", key=False)
        with self.assertRaises(ValueError):
            self.go("claim")
        self.go("resume")
        self.lease = self.go("claim")["lease"]
        self.session("publish")
        with self.assertRaises(ValueError):
            self.begin("publish")
        with self.assertRaises(ValueError):
            self.approve()
        self.approve(self.home.name)
        self.begin("publish")
        self.assertEqual(first, self.stage_state()["actions"][0]["attempt"])

    def test_login_device_checkpoint_recovers_once_without_new_permission(self):
        self.freeze(device=True)
        for kind in ("login", "device"):
            for expected in (True, False):
                wait = self.go("checkpoint", "--lease", self.lease, "--wait-until", kind,
                               "--note", self.key, "--reminder-key", self.id() + kind)
                self.assertEqual(expected, wait["notify_once"])
                self.assertIsNone(self.stage_state()["next_action"])
                reclaimed = self.go("claim")
                self.assertEqual(kind, reclaimed["resume_check"])
                self.lease = reclaimed["lease"]
        for fields in ({}, {"device_verified": False}, {"device_verified": True, "account_matches": False}):
            with self.assertRaises(ValueError):
                self.session("deploy", **fields)
        self.session("deploy", device_verified=True)
        with self.assertRaises(ValueError):
            self.begin("deploy")
        self.approve()
        self.assertTrue(self.approve()["duplicate"])
        self.begin("deploy")

    def test_competing_workers_get_one_attempt(self):
        self.freeze()
        self.approve()
        self.session("deploy")

        def try_begin(_):
            try:
                return self.begin("deploy")
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(1, sum(bool(x) for x in pool.map(try_begin, range(4))))

    def test_device_checkpoint_after_freeze(self):
        self.freeze()
        self.approve()
        self.session("deploy")
        self.go("checkpoint", "--lease", self.lease, "--wait-until", "device", "--note", self.key)
        self.lease = self.go("claim")["lease"]
        with self.assertRaises(ValueError):
            self.begin("deploy")
        with self.assertRaises(ValueError):
            self.session("deploy")
        self.session("deploy", device_verified=True)
        self.begin("deploy")

    def test_legacy_delivery_cannot_add_publication(self):
        self.freeze(actions=None)
        self.approve()
        with self.assertRaises(ValueError):
            self.session("deploy")
        self.session(None)
        attempt = self.begin(None)
        with self.assertRaises(ValueError):
            self.observe(attempt, "published")
        self.observe(attempt, "submitted")
        self.observe(attempt, "received")
        with self.assertRaises(ValueError):
            self.begin(None)

    def test_legacy_email_delivery(self):
        self.freeze(actions=None, email=True)
        self.approve()
        attempt = self.begin(None)
        self.observe(attempt, "sent")
        self.assertTrue(self.observe(attempt, "sent")["duplicate"])
        self.observe(attempt, "received")
        self.assertEqual("received", self.stage_state()["result"])

    def test_invalid_plans_cannot_be_frozen(self):
        for plan in ([], ["publish"], ["deploy", "deploy"], ["deploy", "send"]):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                self.freeze(plan)
        with self.assertRaises(ValueError):
            self.freeze(email=True)


if __name__ == "__main__":
    unittest.main()
