import json

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged("agentic_headless", "post_install", "-at_install")
class TestModuleInstallGuard(TransactionCase):
    """Guard-clause coverage for AgenticApprovalRequest.action_execute_module_install().

    Exercises the two failure modes that must never reach button_immediate_install():
    a not-yet-approved request, and an approved request with no module names on
    record. Never calls the real install path — that stays exercised via the
    daily-loop's live HTTP smoke tests against a running dev-compose instance,
    since it mutates the shared demo database's installed-module state.
    """

    def _make_approval(self, status, modules):
        return self.env["agentic.approval.request"].create({
            "name": "Test module install approval",
            "status": status,
            "risk": "high",
            "requested_by": "test-suite",
            "plan_json": json.dumps({"intent": "module_install", "modules": modules}),
            "normalized_operations_json": json.dumps(
                [{"operation": "module_install", "payload": {"modules": modules}}]
            ),
        })

    def test_pending_approval_refuses_execution(self):
        record = self._make_approval("pending", ["mrp"])
        with self.assertRaises(UserError):
            record.action_execute_module_install()

    def test_rejected_approval_refuses_execution(self):
        record = self._make_approval("rejected", ["mrp"])
        with self.assertRaises(UserError):
            record.action_execute_module_install()

    def test_approved_with_no_modules_in_plan_refuses_execution(self):
        record = self._make_approval("approved", [])
        with self.assertRaises(UserError):
            record.action_execute_module_install()
