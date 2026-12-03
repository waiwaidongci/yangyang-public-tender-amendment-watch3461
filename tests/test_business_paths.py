from service.domain import amendment_recall, notice_rules
from tests.business_support import RoutedCase


class AmendmentWorkflow(RoutedCase):
    def test_phrase_respects_word_boundaries(self):
        self.assertFalse(amendment_recall.contains_phrase(notice_rules.words("Deadlines"), "deadline"))
        self.assertTrue(amendment_recall.contains_phrase(notice_rules.words("Changed Ｄeadline"), "changed deadline"))

    def test_future_amendment_cannot_dispatch(self):
        self.set_policy()
        self.submit(record=self.spec["record"] | {"posted": "2026-10-17"})
        self.approve()
        self.assertEqual(self.call(13, self.query())["total"], 0)

    def test_modified_issuer_requires_fresh_access(self):
        self.populate()
        self.submit(2, record=self.spec["record"] | {"issuer": "regional-office"})
        report = self.call(14, self.query(key=self.key))
        self.assertEqual(report["reason"], "publisher_unconfirmed")

    def test_subscriber_group_filters_delivery(self):
        self.populate()
        fields = self.spec["criteria"] | {"audience": "anonymous"}
        response = self.call(13, self.query(criteria=fields))
        self.assertEqual(response["excluded_totals"], {"audience_blocked": 1})

    def test_delivery_routing_checksum_tracks_material_envelope(self):
        self.populate()
        daily = self.issue()["result"]["dispatch"]
        priority = self.issue(client_ref="urgent", route="priority")["result"]["dispatch"]
        self.assertEqual((daily["route"], priority["route"]), ("daily", "priority"))
        self.assertNotEqual(daily["checksum"], priority["checksum"])

    def test_new_revision_invalidates_existing_notice(self):
        self.populate()
        sent = self.issue()["receipt"]
        self.submit(2, record=self.spec["record"] | {"text": "Deadline set for 5 pm Monday"})
        status = self.call(17, {"day": self.day, "receipt": sent})
        self.assertEqual(status["status"], "stale")
        self.assertEqual(self.issue(client_ref="correction")["result"]["dispatch"]["notice_revision"], 2)
