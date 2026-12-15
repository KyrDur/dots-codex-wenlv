"""Read-only progress checks on input objects. Never access an account or submit."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import unittest

script = Path(__file__).resolve().parents[1] / "wenlv-h5-contests/scripts/progress.py"
spec = importlib.util.spec_from_file_location("contest_progress", script)
progress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(progress)


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.order = self.id()
        self.pin = digest(self.order)
        self.anchor = dict(order=self.order, review_reference="review", release_id="release",
                           track="track", competition="contest", version=1, delivery_sha256=self.pin)
        self.handoff = dict(stopped=False, handoffs=[dict(order=self.order, version=1,
                            delivery_sha256=self.pin, production_status="accepted", acceptance_status="accepted")])
        self.record = dict(self.anchor, facts=["submitted", "entry_registered"],
                           source_sha256=digest(self.anchor), jam_entry_id="entry",
                           observed_at="2020-01-01T00:00:00Z")
        self.url = "https://example.invalid/game"
        self.official = dict(checked_at=self.record["observed_at"], submission=dict(
            id="identity", ref="review", releaseId="release", state="published",
            submittedAt=self.record["observed_at"], gameUrl=self.url, outcome=dict(decision="publish"),
            jam=dict(slug="contest", entryId="entry", tracks=[dict(key="track")]),
            live=dict(url=self.url, listed=True)))

    def check(self, *records):
        return progress.reconcile(self.handoff, self.anchor, [(digest(r), r) for r in records],
                                  self.order, self.pin)

    def test_unknown_never_retries(self):
        self.anchor.update(stage="PUBLISHING", published=True, entry_verified=True)
        result = self.check()
        self.assertEqual(result["next"], "verify_only")
        self.assertFalse(result["published"] or result["entry_verified"] or result["grants_outbound"])

    def test_two_distinct_milestones(self):
        entry = self.check(self.record)
        self.assertTrue(entry["entry_verified"])
        self.assertFalse(entry["published"] or entry["received"])
        posted = self.check(dict(self.record, facts=["published"], public_game_url=self.url))
        self.assertTrue(posted["published"])
        self.assertFalse(posted["entry_verified"] or posted["received"])

    def test_old_evidence_and_duplicate_do_not_change_result(self):
        old = copy.deepcopy(self.official)
        old["submission"].update(state="pending", live={}, outcome={})
        a = self.check(self.official, old, self.official)
        self.assertEqual(a, self.check(old, self.official))
        self.assertEqual(len(a["evidence_sha256"]), 2)
        self.assertTrue(a["published"] and a["entry_verified"])
        self.assertEqual(a["next"], "track_only")
        self.assertFalse(a["received"] or a["grants_outbound"])

    def test_conflicts_block(self):
        for key in ("competition", "track", "release_id", "review_reference", "order", "jam_entry_id"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.check(self.official, dict(self.record, **{key: "mismatch"}))
        self.anchor["version"] += 1
        with self.assertRaises(ValueError):
            self.check(self.official)

    def test_previous_acceptance_cannot_replace_missing_proof(self):
        self.handoff["handoffs"][0]["acceptance_status"] = "pending_delivery"
        with self.assertRaises(ValueError):
            self.check(self.official)

    def test_private_preview_is_not_publication(self):
        self.official["submission"]["live"]["listed"] = False
        with self.assertRaises(ValueError):
            self.check(self.official)

    def test_stopped_and_rejected(self):
        refusal = dict(self.record, facts=["rejected"])
        a = self.check(refusal, self.official)
        self.assertEqual(a["next"], "check_conflict")
        self.assertFalse(a["published"] or a["entry_verified"])
        self.handoff["stopped"] = True
        self.assertEqual(self.check(self.official)["next"], "stopped")


if __name__ == "__main__":
    unittest.main()
