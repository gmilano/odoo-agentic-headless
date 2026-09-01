from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import (
    apply_create_company_default,
    company_scope_check,
    foreign_company_records,
    resolve_company_scope,
)


@tagged("agentic_headless", "post_install", "-at_install")
class _CompanyScopeTestCase(TransactionCase):
    """Shared setup: stub odoo.http.request so the company-scope helpers
    (which read request.env / request.env.company) can run inside a plain
    TransactionCase, mirroring the pattern established in
    test_prune_audit_logs_guard.py.
    """

    def setUp(self):
        super().setUp()

        class _RequestStub:
            pass

        self.request_stub = _RequestStub()
        self.request_stub.env = self.env
        patcher = patch.object(agentic_main, "request", self.request_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.active_company = self.env.company
        self.other_company = self.env["res.company"].create({
            "name": "AH-0156 Test Foreign Co",
        })


@tagged("agentic_headless", "post_install", "-at_install")
class TestResolveCompanyScope(_CompanyScopeTestCase):
    """Native coverage for resolve_company_scope(), the read-path helper
    behind business_snapshot/business_events/nl_search/etc. Previously only
    exercised indirectly via live HTTP smoke in daily-loop notes (AH-0139
    through AH-0149); no dedicated native TransactionCase test existed.
    """

    def test_all_companies_true_bypasses_scope(self):
        scope = resolve_company_scope({"all_companies": True})
        self.assertIsNone(scope["domain_clause"])
        self.assertFalse(scope["report"]["scoped"])
        self.assertIsNone(scope["report"]["company_id"])
        self.assertEqual(scope["report"]["reason"], "all_companies=true requested")

    def test_no_payload_defaults_to_caller_active_company(self):
        scope = resolve_company_scope({})
        self.assertTrue(scope["report"]["scoped"])
        self.assertEqual(scope["report"]["company_id"], self.active_company.id)
        self.assertFalse(scope["report"]["requested"])
        self.assertEqual(
            scope["domain_clause"],
            ["|", ("company_id", "=", False), ("company_id", "=", self.active_company.id)],
        )

    def test_explicit_company_id_overrides_active_company(self):
        scope = resolve_company_scope({"company_id": self.other_company.id})
        self.assertTrue(scope["report"]["scoped"])
        self.assertEqual(scope["report"]["company_id"], self.other_company.id)
        self.assertTrue(scope["report"]["requested"])
        self.assertEqual(
            scope["domain_clause"],
            ["|", ("company_id", "=", False), ("company_id", "=", self.other_company.id)],
        )


@tagged("agentic_headless", "post_install", "-at_install")
class TestApplyCreateCompanyDefault(_CompanyScopeTestCase):
    """Native coverage for apply_create_company_default(), the create-path
    counterpart added in AH-0153. Previously verified only via live HTTP
    smoke against res.partner in the AH-0153 daily note.
    """

    def test_defaults_company_id_when_missing(self):
        model = self.env["res.partner"].sudo()
        values = apply_create_company_default(model, {"name": "AH-0156 partner"})
        self.assertEqual(values.get("company_id"), self.active_company.id)

    def test_does_not_override_explicit_company_id(self):
        model = self.env["res.partner"].sudo()
        values = apply_create_company_default(
            model, {"name": "AH-0156 partner", "company_id": self.other_company.id}
        )
        self.assertEqual(values.get("company_id"), self.other_company.id)

    def test_original_values_dict_is_not_mutated_in_place(self):
        # apply_create_company_default should return a copy when it defaults
        # company_id, not mutate the caller's dict in place.
        model = self.env["res.partner"].sudo()
        original = {"name": "AH-0156 partner"}
        result = apply_create_company_default(model, original)
        self.assertNotIn("company_id", original)
        self.assertIn("company_id", result)

    def test_no_op_for_model_without_company_id_field(self):
        model = self.env["res.country"].sudo()
        values = apply_create_company_default(model, {"name": "AH-0156 Nowhere"})
        self.assertNotIn("company_id", values)


@tagged("agentic_headless", "post_install", "-at_install")
class TestForeignCompanyRecords(_CompanyScopeTestCase):
    """Native coverage for foreign_company_records(), the write-guard helper
    behind /agentic/v1/write, execute_plan and /agentic/v1/call's
    cross-company block (AH-0153/AH-0154). Previously verified only via
    live HTTP smoke with a manually-created second company/partner.
    """

    def test_records_in_active_company_are_not_foreign(self):
        model = self.env["res.partner"].sudo()
        partner = model.create({"name": "AH-0156 home partner", "company_id": self.active_company.id})
        foreign = foreign_company_records(model, partner)
        self.assertEqual(len(foreign), 0)

    def test_records_in_other_company_are_foreign(self):
        model = self.env["res.partner"].sudo()
        partner = model.create({"name": "AH-0156 foreign partner", "company_id": self.other_company.id})
        foreign = foreign_company_records(model, partner)
        self.assertEqual(foreign.ids, partner.ids)

    def test_shared_records_with_no_company_are_not_foreign(self):
        model = self.env["res.partner"].sudo()
        partner = model.create({"name": "AH-0156 shared partner", "company_id": False})
        foreign = foreign_company_records(model, partner)
        self.assertEqual(len(foreign), 0)

    def test_mixed_recordset_returns_only_foreign_subset(self):
        model = self.env["res.partner"].sudo()
        home = model.create({"name": "AH-0156 home 2", "company_id": self.active_company.id})
        foreign_partner = model.create({"name": "AH-0156 foreign 2", "company_id": self.other_company.id})
        shared = model.create({"name": "AH-0156 shared 2", "company_id": False})
        records = home + foreign_partner + shared
        foreign = foreign_company_records(model, records)
        self.assertEqual(foreign.ids, foreign_partner.ids)

    def test_no_op_for_model_without_company_id_field(self):
        model = self.env["res.country"].sudo()
        countries = model.search([], limit=2)
        foreign = foreign_company_records(model, countries)
        self.assertEqual(len(foreign), 0)


@tagged("agentic_headless", "post_install", "-at_install")
class TestCompanyScopeCheck(_CompanyScopeTestCase):
    """Native coverage for company_scope_check(), the multi_company_readiness
    (AH-0138) probe that reports whether a given model exists and carries a
    company_id field. Previously only exercised indirectly via live HTTP
    smoke of /agentic/v1/multi_company_readiness in daily-loop notes.
    """

    def test_company_scoped_model_reports_has_company_id(self):
        result = company_scope_check("res.partner", "Contacts")
        self.assertEqual(result, {
            "model": "res.partner",
            "domain": "Contacts",
            "available": True,
            "has_company_id": True,
        })

    def test_model_without_company_id_field(self):
        result = company_scope_check("res.country", "Geography")
        self.assertEqual(result, {
            "model": "res.country",
            "domain": "Geography",
            "available": True,
            "has_company_id": False,
        })

    def test_unknown_model_reports_unavailable(self):
        result = company_scope_check("no.such.model", "Nowhere")
        self.assertEqual(result, {
            "model": "no.such.model",
            "domain": "Nowhere",
            "available": False,
            "has_company_id": None,
        })
