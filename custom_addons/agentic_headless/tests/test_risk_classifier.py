from odoo.tests.common import BaseCase, tagged

from odoo.addons.agentic_headless.controllers.main import classify_operations_risk


@tagged("agentic_headless", "post_install", "-at_install")
class TestRiskClassifier(BaseCase):
    """Native Odoo test-runner coverage for classify_operations_risk().

    Previously this logic was only ever exercised by throwaway standalone
    harness scripts written fresh each daily-loop run (stubbing the `odoo`
    package). Running inside the real Odoo test runner means the real
    `odoo` package, `odoo.fields`, and addon import machinery are exercised
    for real, and the suite is repeatable via
    `odoo -u agentic_headless --test-enable --test-tags agentic_headless
    --stop-after-init`.
    """

    def test_read_only_plan_is_low_risk(self):
        result = classify_operations_risk([
            {"operation": "search_read", "model": "res.partner", "payload": {"domain": []}},
        ])
        self.assertEqual(result["risk"], "low")
        self.assertFalse(result["requires_approval"])
        self.assertFalse(result["financial"])
        self.assertFalse(result["destructive"])

    def test_create_plan_is_medium_risk(self):
        result = classify_operations_risk([
            {"operation": "create", "model": "res.partner", "payload": {"values": {"name": "Acme"}}},
        ])
        self.assertEqual(result["risk"], "medium")
        self.assertTrue(result["requires_approval"])
        self.assertFalse(result["financial"])

    def test_financial_write_is_high_risk(self):
        result = classify_operations_risk([
            {"operation": "write", "model": "account.move", "payload": {"id": 1, "values": {"amount_total": 100}}},
        ])
        self.assertEqual(result["risk"], "high")
        self.assertTrue(result["financial"])
        self.assertTrue(result["requires_approval"])

    def test_destructive_unlink_is_high_risk(self):
        result = classify_operations_risk([
            {"operation": "unlink", "model": "res.partner", "payload": {"id": 1}},
        ])
        self.assertEqual(result["risk"], "high")
        self.assertTrue(result["destructive"])

    def test_arbitrary_call_is_high_risk(self):
        result = classify_operations_risk([
            {"operation": "call", "model": "res.partner", "payload": {"method": "action_archive"}},
        ])
        self.assertEqual(result["risk"], "high")

    def test_state_sensitive_field_write_is_high_risk(self):
        result = classify_operations_risk([
            {"operation": "write", "model": "sale.order", "payload": {"id": 1, "values": {"state": "sale"}}},
        ])
        self.assertEqual(result["risk"], "high")

    def test_mixed_plan_takes_highest_risk(self):
        result = classify_operations_risk([
            {"operation": "search_read", "model": "res.partner", "payload": {"domain": []}},
            {"operation": "create", "model": "res.partner", "payload": {"values": {"name": "Acme"}}},
        ])
        self.assertEqual(result["risk"], "medium")
        self.assertEqual(result["operation_count"], 2)

    def test_empty_plan_is_low_risk(self):
        result = classify_operations_risk([])
        self.assertEqual(result["risk"], "low")
        self.assertEqual(result["operation_count"], 0)

    def test_malformed_operation_is_high_risk(self):
        result = classify_operations_risk(["not-a-dict"])
        self.assertEqual(result["risk"], "high")
