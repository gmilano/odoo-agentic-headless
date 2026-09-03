import json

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
        self.assertIsNone(scope["error"])
        self.assertFalse(scope["report"]["scoped"])
        self.assertIsNone(scope["report"]["company_id"])
        self.assertEqual(scope["report"]["reason"], "all_companies=true requested")

    def test_no_payload_defaults_to_caller_active_company(self):
        scope = resolve_company_scope({})
        self.assertIsNone(scope["error"])
        self.assertTrue(scope["report"]["scoped"])
        self.assertEqual(scope["report"]["company_id"], self.active_company.id)
        self.assertFalse(scope["report"]["requested"])
        self.assertEqual(
            scope["domain_clause"],
            ["|", ("company_id", "=", False), ("company_id", "=", self.active_company.id)],
        )

    def test_explicit_company_id_overrides_active_company(self):
        scope = resolve_company_scope({"company_id": self.other_company.id})
        self.assertIsNone(scope["error"])
        self.assertTrue(scope["report"]["scoped"])
        self.assertEqual(scope["report"]["company_id"], self.other_company.id)
        self.assertTrue(scope["report"]["requested"])
        self.assertEqual(
            scope["domain_clause"],
            ["|", ("company_id", "=", False), ("company_id", "=", self.other_company.id)],
        )


@tagged("agentic_headless", "post_install", "-at_install")
class TestResolveCompanyScopeValidation(_CompanyScopeTestCase):
    """AH-0158: an explicitly requested company_id used to be trusted verbatim,
    so an unknown or malformed id produced a well-formed domain clause matching
    only company-shared records — an authoritative-looking, mostly-empty
    comprehension payload claiming `scoped: true, company_id: 999` instead of
    an error. These tests pin the validation that now rejects it.
    """

    def _error_body(self, scope):
        """Decode the werkzeug Response that resolve_company_scope returns in
        its `error` slot (built by json_error/json_response)."""
        response = scope["error"]
        self.assertIsNotNone(response)
        return response.status_code, json.loads(response.get_data(as_text=True))

    def _unused_company_id(self):
        highest = self.env["res.company"].sudo().search([], order="id desc", limit=1)
        return (highest.id or 0) + 1000

    def test_unknown_company_id_is_rejected(self):
        unknown_id = self._unused_company_id()
        scope = resolve_company_scope({"company_id": unknown_id})
        status, body = self._error_body(scope)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "unknown_company")
        self.assertIsNone(scope["domain_clause"])
        self.assertFalse(scope["report"]["scoped"])
        self.assertIsNone(scope["report"]["company_id"])
        self.assertEqual(scope["report"]["requested_company_id"], unknown_id)

    def test_non_numeric_company_id_is_rejected(self):
        scope = resolve_company_scope({"company_id": "not-a-company"})
        status, body = self._error_body(scope)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_company_id")
        self.assertIsNone(scope["domain_clause"])
        self.assertEqual(scope["report"]["requested_company_id"], "not-a-company")

    def test_zero_and_negative_company_id_are_rejected(self):
        for bad_id in (0, -1):
            with self.subTest(company_id=bad_id):
                scope = resolve_company_scope({"company_id": bad_id})
                status, body = self._error_body(scope)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], "invalid_company_id")
                self.assertIsNone(scope["domain_clause"])

    def test_numeric_string_company_id_is_accepted(self):
        # optional_int() already coerced these; validation must not regress
        # callers that pass company_id as a query-string value.
        scope = resolve_company_scope({"company_id": str(self.other_company.id)})
        self.assertIsNone(scope["error"])
        self.assertEqual(scope["report"]["company_id"], self.other_company.id)

    def test_empty_and_false_company_id_fall_back_to_active_company(self):
        # `company_id: false` / "" mean "unspecified", not "invalid": callers
        # (and MCP clients that always send the key) must keep defaulting to
        # the caller's active company rather than getting a 400.
        for unspecified in (None, "", False):
            with self.subTest(company_id=unspecified):
                scope = resolve_company_scope({"company_id": unspecified})
                self.assertIsNone(scope["error"])
                self.assertTrue(scope["report"]["scoped"])
                self.assertEqual(scope["report"]["company_id"], self.active_company.id)

    def test_all_companies_short_circuits_before_validation(self):
        # all_companies=true opts out of scoping entirely, so a stale/garbage
        # company_id riding along in the same payload must not 400 the call.
        scope = resolve_company_scope({"all_companies": True, "company_id": "garbage"})
        self.assertIsNone(scope["error"])
        self.assertIsNone(scope["domain_clause"])
        self.assertFalse(scope["report"]["scoped"])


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

    def test_ignores_unrelated_payload_dict_with_company_id_key(self):
        # AH-0159: apply_create_company_default only ever takes (model, values)
        # -- there is no separate top-level `payload["company_id"]` override,
        # by design (see the docstring). Passing a values dict that happens to
        # carry a sibling "payload" key must not be mistaken for one; only a
        # literal `values["company_id"]` should ever win.
        model = self.env["res.partner"].sudo()
        values = apply_create_company_default(
            model,
            {"name": "AH-0159 partner", "payload": {"company_id": self.other_company.id}},
        )
        self.assertEqual(values.get("company_id"), self.active_company.id)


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
