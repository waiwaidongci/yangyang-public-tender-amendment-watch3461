"""Quota-bound batches: coverage ranking, contract dedup and correction replays."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

from tests.business_support import RoutedCase


def settings_for(*topics):
    vocabulary = {"submission": ["deadline", "closing"],
                  "eligibility": ["qualifications", "accreditation"],
                  "pricing": ["price", "cost"]}
    return {"sectors": ["works", "equipment"], "minimum_weight": 2,
            "vocabulary": {topic: vocabulary[topic] for topic in topics}}


class BatchCase(RoutedCase):
    def setUp(self):
        super().setUp()
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def set_batch_policy(self, *topics):
        settings = settings_for(*(topics or ("submission", "eligibility", "pricing")))
        self.call(0, {"version": "batch-v1", "settings": settings})
        self.call(1, {"version": "batch-v1", "starts": "2026-10-01"})

    def add(self, key, record):
        self.call(5, {"key": key, "revision": 1, "data": record})
        self.call(9, {"key": key, "version": 1, "starts": "2026-10-02",
                      "config": self.spec["control"]})

    def criteria(self, topics, **extra):
        return {"topics": list(topics), "sector": "works", "audience": "contractors"} | extra

    def batch(self, **extra):
        return self.call(22, {"day": self.day, "quota": 2,
                              "criteria": self.criteria(("submission", "eligibility")),
                              "client": "operator", "client_ref": "batch-001"} | extra)

    def plan(self, **extra):
        return self.call(21, {"day": self.day, "quota": 2,
                              "criteria": self.criteria(("submission", "eligibility"))} | extra)

    def status(self, **extra):
        return self.call(23, {"client": "operator", "client_ref": "batch-001"} | extra)


class CoverageRanking(BatchCase):
    def test_prefers_the_record_covering_more_subscribed_topics(self):
        self.set_batch_policy()
        narrow = self.spec["record"]
        wide = narrow | {"reference": "PW-90", "heading": "Deadline and qualifications",
                         "text": "deadline qualifications"}
        self.add("SOURCE-71", narrow)
        self.add("SOURCE-90", wide)
        report = self.plan(quota=1)
        self.assertEqual([entry["reference"] for entry in report["selected"]], ["PW-90"])
        self.assertEqual(report["covered_topics"], ["eligibility", "submission"])

    def test_equal_coverage_breaks_on_original_score_sum(self):
        self.set_batch_policy()
        weak = self.spec["record"] | {"reference": "PW-90", "materiality": 2,
                                      "heading": "Deadline changed", "text": "ordinary notice"}
        strong = self.spec["record"] | {"reference": "PW-91", "materiality": 5,
                                        "heading": "Closing and deadline", "text": "closing"}
        self.add("SOURCE-90", weak)
        self.add("SOURCE-91", strong)
        report = self.plan(quota=1)
        self.assertEqual([entry["reference"] for entry in report["selected"]], ["PW-91"])
        self.assertEqual(report["selected"][0]["coverage"], 1)
        self.assertEqual(report["selected"][0]["score_sum"], 9.25)

    def test_selection_respects_the_quota(self):
        self.set_batch_policy()
        for index, reference in enumerate(("PW-90", "PW-91", "PW-92")):
            self.add(f"SOURCE-{90 + index}",
                     self.spec["record"] | {"reference": reference})
        report = self.plan(quota=2)
        self.assertEqual(len(report["selected"]), 2)
        self.assertEqual(report["remaining"], 0)


class ContractDedup(BatchCase):
    def test_one_notice_per_contract(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        self.add("SOURCE-72", self.spec["record"] | {"materiality": 5})
        issued = self.batch(quota=3)
        self.assertEqual([entry["reference"] for entry in issued["issued"]], ["PW-08"])
        self.assertEqual(issued["issued"][0]["key"], "SOURCE-72")

    def test_issued_notice_keeps_its_slot_and_contract(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        first = self.batch(quota=2, client_ref="batch-001")
        second = self.plan(quota=3)
        self.assertEqual(second["occupied"], 1)
        self.assertTrue(all(entry["reference"] != "PW-08" for entry in second["selected"]))
        self.assertEqual(len(first["issued"]), 1)


class CorrectionReplay(BatchCase):
    def test_held_notice_only_counts_topics_still_matching(self):
        self.set_batch_policy()
        dual = self.spec["record"] | {"reference": "PW-90",
            "heading": "Deadline and qualifications", "text": "deadline qualifications"}
        other = self.spec["record"] | {"reference": "PW-91",
            "heading": "Accreditation", "text": "qualifications only"}
        self.add("SOURCE-90", dual)
        self.batch(quota=2)
        corrected = dual | {"heading": "Deadline changed", "text": "deadline only"}
        self.call(5, {"key": "SOURCE-90", "revision": 2, "data": corrected})
        report = self.status()
        held = next(entry for entry in report["current"]["held"]
                    if entry["reference"] == "PW-90")
        self.assertEqual([topic["topic"] for topic in held["valid_topics"]], ["submission"])
        self.assertEqual(report["current"]["covered_topics"], ["submission"])

    def test_remaining_slots_are_replanned_after_correction(self):
        self.set_batch_policy()
        dual = self.spec["record"] | {"reference": "PW-90",
            "heading": "Deadline and qualifications", "text": "deadline qualifications"}
        extra = self.spec["record"] | {"reference": "PW-93",
            "heading": "Accreditation", "text": "qualifications only"}
        self.add("SOURCE-90", dual)
        self.batch(quota=2)
        self.add("SOURCE-93", extra)
        corrected = dual | {"heading": "Deadline changed", "text": "deadline only"}
        self.call(5, {"key": "SOURCE-90", "revision": 2, "data": corrected})
        report = self.status()
        self.assertEqual(report["current"]["occupied"], 1)
        self.assertEqual([entry["reference"] for entry in report["current"]["selected"]],
                         ["PW-93"])
        self.assertEqual(report["current"]["covered_topics"], ["eligibility", "submission"])

    def test_withdrawn_held_notice_still_occupies_a_slot(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        self.batch(quota=2)
        self.call(5, {"key": "SOURCE-71", "revision": 2, "active": False, "data": {}})
        report = self.status()
        self.assertEqual(report["current"]["occupied"], 1)
        self.assertEqual(report["current"]["covered_topics"], [])


class IssuanceAndRetry(BatchCase):
    def test_cancelled_batch_notice_releases_its_slot(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        self.add("SOURCE-92", self.spec["other_record"])
        issued = self.batch(quota=2, criteria=self.criteria(("submission",)))
        first = issued["issued"][0]["receipt"]
        revoked = self.call(18, {"receipt": first})
        self.assertEqual(revoked["status"], "cancelled")
        report = self.status()
        self.assertEqual(report["current"]["occupied"], 1)
        self.assertEqual([entry["status"] for entry in report["receipts"]],
                         ["cancelled", "issued"])

    def test_requested_keys_never_exceed_the_current_selection(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        issued = self.batch(quota=1, keys=["SOURCE-71"])
        self.assertEqual([entry["key"] for entry in issued["issued"]], ["SOURCE-71"])
        blocked = self.batch(quota=1, client_ref="batch-002",
                             keys=["SOURCE-92"])
        self.assertEqual(blocked["issued"], [])
        self.assertEqual(blocked["skipped"], ["SOURCE-92"])

    def test_retry_returns_the_same_receipts_without_resending(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        payload = {"day": self.day, "quota": 2,
                   "criteria": self.criteria(("submission",)),
                   "client": "operator", "client_ref": "batch-001"}
        first = self.call(22, payload)
        again = self.call(22, payload)
        self.assertEqual([entry["receipt"] for entry in first["issued"]],
                         [entry["receipt"] for entry in again["issued"]])
        self.assertEqual(first["batch"], again["batch"])

    def test_idempotency_key_replays_a_batch(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        payload = {"day": self.day, "quota": 2,
                   "criteria": self.criteria(("submission",)),
                   "client": "operator", "client_ref": "batch-001"}
        first, replayed = self.app.dispatch("dispatch-batch", payload, "once")
        second, repeated = self.app.dispatch("dispatch-batch", payload, "once")
        self.assertFalse(replayed)
        self.assertTrue(repeated)
        self.assertEqual(first, second)

    def test_client_reference_cannot_describe_a_different_batch(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        self.batch(quota=1)
        code = self.rejects(409, 22, {"day": self.day, "quota": 2,
                                      "criteria": self.criteria(("submission",)),
                                      "client": "operator", "client_ref": "batch-001"})
        self.assertEqual(code, "reference_conflict")

    def test_stale_plan_digest_is_rejected(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        planned = self.plan(quota=1)
        self.call(5, {"key": "SOURCE-71", "revision": 2, "data": self.spec["other_record"]})
        code = self.rejects(409, 22, {"day": self.day, "quota": 1,
                                      "criteria": self.criteria(("submission",)),
                                      "client": "operator", "client_ref": "batch-001",
                                      "selection": planned["selection"]})
        self.assertEqual(code, "candidate_stale")

    def test_plan_digest_matches_the_issued_selection(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        planned = self.plan(quota=1)
        issued = self.batch(quota=1, selection=planned["selection"])
        self.assertEqual([entry["reference"] for entry in issued["issued"]],
                         [entry["reference"] for entry in planned["selected"]])

    def test_status_reads_receipts_and_current_coverage(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        issued = self.batch(quota=1)
        by_receipt = self.call(17, {"receipt": issued["issued"][0]["receipt"],
                                    "day": self.day})
        self.assertEqual(by_receipt["batch"], issued["batch"])
        self.assertEqual(by_receipt["current"]["covered_topics"], ["submission"])


class BatchEligibility(BatchCase):
    def test_applies_the_original_eligibility_filters(self):
        self.set_batch_policy()
        self.add("SOURCE-71", self.spec["record"])
        self.call(9, {"key": "SOURCE-71", "version": 2, "starts": "2026-10-03",
                      "config": self.spec["block"]})
        report = self.plan()
        self.assertEqual(report["selected"], [])
        self.assertEqual(report["excluded_totals"], {"publisher_unconfirmed": 1})

    def test_rejects_an_unknown_subscribed_topic(self):
        self.set_batch_policy()
        code = self.rejects(422, 21, {"day": self.day, "quota": 2,
                                      "criteria": {"topics": ["pricing-unknown"],
                                                   "sector": "works",
                                                   "audience": "contractors"}})
        self.assertEqual(code, "invalid_action_input")


class ConcurrentOrdering(unittest.TestCase):
    def test_issuance_and_correction_commit_in_ledger_order(self):
        from concurrent.futures import ThreadPoolExecutor

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "race.sqlite3"
        spec = json.loads(Path("fixtures/contract-examples.json").read_text())
        app = Application(path, workflow.configure, workflow.ACTIONS,
                          workflow.REPLAY_ACTIONS)

        def send(name, body):
            return app.dispatch(name, body)[0]

        send("stage-notice-rules", {"version": "v1", "settings": settings_for("submission")})
        send("activate-notice-rules", {"version": "v1", "starts": "2026-10-01"})
        send("ingest-amendment", {"key": "SOURCE-71", "revision": 1, "data": spec["record"]})
        send("authorize-publisher", {"key": "SOURCE-71", "version": 1,
                                     "starts": "2026-10-02", "config": spec["control"]})
        criteria = {"topics": ["submission"], "sector": "works", "audience": "contractors"}
        payload = {"day": "2026-10-09", "quota": 1, "criteria": criteria,
                   "client": "operator", "client_ref": "race-001"}

        def issue(_):
            try:
                return "issued", send("dispatch-batch", payload)["issued"]
            except ServiceError as error:
                return error.code, []

        def correct(_):
            send("ingest-amendment", {"key": "SOURCE-71", "revision": 2,
                                      "data": spec["other_record"]})
            return "corrected", []

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda index: issue(index) if index % 2 else correct(index),
                                    range(12)))
        issued = [entry["receipt"] for value, entries in results for entry in entries]
        # Retries under one client reference return the same receipt or fail;
        # the slot is never issued twice.
        self.assertLessEqual(len(set(issued)), 1)
        report = send("dispatch-batch-status", {"client": "operator",
                                                "client_ref": "race-001"})
        self.assertEqual(report["current"]["occupied"], 1)
        self.assertLessEqual(len(report["receipts"]), 1)


if __name__ == "__main__":
    unittest.main()
