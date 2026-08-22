import json

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


@tagged("agentic_headless", "post_install", "-at_install")
class TestPruneAuditLogsExecuteGuard(TransactionCase):
    """Guard-clause coverage for AgenticApprovalRequest.action_execute_prune_audit_logs().

    Mirrors test_module_install_guard.py's pattern: exercises the failure modes
    that must never reach the actual `agentic.request.log` deletion — a
    not-yet-approved request, and an approved request whose plan_json carries an
    invalid retention_days (missing, non-int, zero, or negative). Never calls the
    real prune path with a valid plan — that stays exercised via the daily-loop's
    live HTTP smoke tests, since it permanently deletes rows from a shared
    demo database (no soft-delete field on agentic.request.log).
    """

    def _make_approval(self, status, plan_extra):
        plan = {"intent": "prune_audit_logs"}
        plan.update(plan_extra)
        return self.env["agentic.approval.request"].create({
            "name": "Test prune audit logs approval",
            "status": status,
            "risk": "high",
            "requested_by": "test-suite",
            "plan_json": json.dumps(plan),
            "normalized_operations_json": json.dumps(
                [{"operation": "prune_audit_logs", "payload": {k: v for k, v in plan_extra.items()}}]
            ),
        })

    def test_pending_approval_refuses_execution(self):
        record = self._make_approval("pending", {"retention_days": 30})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()

    def test_rejected_approval_refuses_execution(self):
        record = self._make_approval("rejected", {"retention_days": 30})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()

    def test_approved_with_missing_retention_days_refuses_execution(self):
        record = self._make_approval("approved", {})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()

    def test_approved_with_zero_retention_days_refuses_execution(self):
        record = self._make_approval("approved", {"retention_days": 0})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()

    def test_approved_with_negative_retention_days_refuses_execution(self):
        record = self._make_approval("approved", {"retention_days": -5})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()

    def test_approved_with_non_int_retention_days_refuses_execution(self):
        record = self._make_approval("approved", {"retention_days": "30"})
        with self.assertRaises(UserError):
            record.action_execute_prune_audit_logs()
