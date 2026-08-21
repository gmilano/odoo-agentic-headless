import json
from unittest.mock import patch

from odoo.http import Response
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import validate_approval_reference


@tagged("agentic_headless", "post_install", "-at_install")
class TestPruneAuditLogsApprovalGuard(TransactionCase):
    """Native coverage for validate_approval_reference() as used by prune_audit_logs.

    AH-0150's daily-loop note flagged that the consumed/rejected/status-mismatch
    rejection path (``approval_reference_not_approved``) was only exercised
    indirectly via live HTTP smoke, since the demo run's second call
    short-circuited on ``expired_count == 0`` before reaching reference
    validation. This exercises validate_approval_reference() directly against
    real agentic.approval.request records, mirroring
    test_module_install_guard.py's TransactionCase pattern.

    validate_approval_reference() reads odoo.http.request.env, which is not
    populated inside TransactionCase; patched at the module level to a stub
    exposing only ``.env = self.env`` so the real search/compare logic runs
    against this test's real transaction.
    """

    def setUp(self):
        super().setUp()

        class _RequestStub:
            pass

        stub = _RequestStub()
        stub.env = self.env
        patcher = patch.object(agentic_main, "request", stub)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _synthetic_operations(self, retention_days):
        return [{"operation": "prune_audit_logs", "payload": {"retention_days": retention_days}}]

    def _make_approval(self, status, retention_days):
        operations = self._synthetic_operations(retention_days)
        return self.env["agentic.approval.request"].create({
            "name": "Test prune_audit_logs approval",
            "status": status,
            "risk": "high",
            "requested_by": "test-suite",
            "plan_json": json.dumps({"intent": "prune_audit_logs", "retention_days": retention_days}),
            "normalized_operations_json": json.dumps(operations, default=str, sort_keys=True),
        })

    def _assert_error(self, result, expected_code, expected_status):
        self.assertIsInstance(result, Response)
        self.assertEqual(result.status_code, expected_status)
        body = json.loads(result.data)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], expected_code)

    def test_pending_reference_is_rejected(self):
        record = self._make_approval("pending", 30)
        result = validate_approval_reference(record.approval_reference, self._synthetic_operations(30))
        self._assert_error(result, "approval_reference_not_approved", 403)

    def test_rejected_reference_is_rejected(self):
        record = self._make_approval("rejected", 30)
        result = validate_approval_reference(record.approval_reference, self._synthetic_operations(30))
        self._assert_error(result, "approval_reference_not_approved", 403)

    def test_consumed_reference_is_rejected(self):
        record = self._make_approval("consumed", 30)
        result = validate_approval_reference(record.approval_reference, self._synthetic_operations(30))
        self._assert_error(result, "approval_reference_not_approved", 403)

    def test_unknown_reference_is_rejected(self):
        result = validate_approval_reference("AHR-DOES-NOT-EXIST", self._synthetic_operations(30))
        self._assert_error(result, "approval_reference_unknown", 404)

    def test_approved_reference_with_mismatched_retention_days_is_rejected(self):
        record = self._make_approval("approved", 30)
        # Same reference, but the caller now asks to prune a different retention
        # window than what was actually approved.
        result = validate_approval_reference(record.approval_reference, self._synthetic_operations(60))
        self._assert_error(result, "approval_reference_plan_mismatch", 403)

    def test_approved_reference_with_matching_operations_returns_record(self):
        record = self._make_approval("approved", 30)
        result = validate_approval_reference(record.approval_reference, self._synthetic_operations(30))
        self.assertNotIsInstance(result, Response)
        self.assertEqual(result.id, record.id)
