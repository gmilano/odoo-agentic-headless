import json

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers.main import module_install_status_summary


@tagged("agentic_headless", "post_install", "-at_install")
class TestModuleInstallStatusSummary(TransactionCase):
    """Coverage for module_install_status_summary(), which combines an
    agentic.approval.request's status with its (optional) scheduled ir.cron job
    so /agentic/v1/module_install_status can tell a caller whether an async
    module install is pending, still running, failed and retrying, failed and
    deactivated, or actually consumed — instead of the caller polling silence.
    """

    def _make_approval(self, status, modules=None):
        modules = modules if modules is not None else ["mrp"]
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

    def test_pending_summary(self):
        record = self._make_approval("pending")
        summary, narrative = module_install_status_summary(record, None)
        self.assertEqual(summary, "pending_approval")
        self.assertIn(record.approval_reference, narrative)

    def test_rejected_summary(self):
        record = self._make_approval("rejected")
        summary, _ = module_install_status_summary(record, None)
        self.assertEqual(summary, "rejected")

    def test_approved_without_cron_is_not_scheduled(self):
        record = self._make_approval("approved")
        summary, _ = module_install_status_summary(record, None)
        self.assertEqual(summary, "approved_not_scheduled")

    def test_approved_with_active_cron_no_failures_is_pending(self):
        record = self._make_approval("approved")
        cron_payload = {
            "cron_id": 1,
            "cron_name": "test cron",
            "active": True,
            "failure_count": 0,
            "first_failure_date": False,
            "nextcall": None,
        }
        summary, _ = module_install_status_summary(record, cron_payload)
        self.assertEqual(summary, "scheduled_pending")

    def test_approved_with_failures_and_active_cron_is_retrying(self):
        record = self._make_approval("approved")
        cron_payload = {
            "cron_id": 1,
            "cron_name": "test cron",
            "active": True,
            "failure_count": 2,
            "first_failure_date": "2026-08-17 10:00:00",
            "nextcall": None,
        }
        summary, narrative = module_install_status_summary(record, cron_payload)
        self.assertEqual(summary, "scheduled_failed_retrying")
        self.assertIn("2", narrative)

    def test_approved_with_failures_and_inactive_cron_is_deactivated(self):
        record = self._make_approval("approved")
        cron_payload = {
            "cron_id": 1,
            "cron_name": "test cron",
            "active": False,
            "failure_count": 5,
            "first_failure_date": "2026-08-17 10:00:00",
            "nextcall": None,
        }
        summary, _ = module_install_status_summary(record, cron_payload)
        self.assertEqual(summary, "scheduled_failed_deactivated")

    def test_consumed_summary(self):
        record = self._make_approval("approved")
        record.action_mark_consumed(execution_result_json=json.dumps({"executed_count": 1}))
        summary, _ = module_install_status_summary(record, None)
        self.assertEqual(summary, "consumed")
