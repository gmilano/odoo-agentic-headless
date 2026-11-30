import json
import os
import re

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs

from odoo import fields as odoo_fields
from odoo.http import Response
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import AgenticHeadlessController

_ENV_KEYS = (
    "AGENTIC_HEADLESS_API_KEY",
    "AGENTIC_HEADLESS_API_KEYS",
    "AGENTIC_HEADLESS_PROFILE",
    "AGENTIC_HEADLESS_COMPANY_ALLOWLIST",
)


class _UserAgentStub:
    """Minimal stand-in for werkzeug's parsed User-Agent object: the
    controller layer only ever reads the ``.string`` attribute
    (log_ui_execution)."""

    def __init__(self, value):
        self.string = value


class _HttpRequestStub:
    """Minimal stand-in for werkzeug's request object.

    Exposes just what the controller layer touches: ``headers`` (auth
    header lookup in require_api_key/resolve_active_profile), ``get_data``
    (read_json's JSON body decode), ``path`` (log_api_response's
    operation-name derivation), and ``remote_addr``/``user_agent``
    (log_ui_execution's audit-log row for `/agentic/ui/approvals/.../execute`).
    """

    def __init__(self, body=None, path="/agentic/v1/test", headers=None, remote_addr="127.0.0.1", user_agent="dispatch-test-agent/1.0"):
        self.headers = dict(headers or {})
        self._body = json.dumps(body) if body is not None else "{}"
        self.path = path
        self.remote_addr = remote_addr
        self.user_agent = _UserAgentStub(user_agent)

    def get_data(self, as_text=False):
        return self._body if as_text else self._body.encode()


@tagged("agentic_headless", "post_install", "-at_install")
class _ControllerDispatchTestCase(TransactionCase):
    """Shared setup for route-level dispatch tests.

    AH-0157/AH-0159/AH-0160's daily notes repeatedly flagged the same gap:
    every native test so far calls a helper function (require_api_key,
    enforce_profile, resolve_company_scope, ...) directly, never the actual
    bound `@http.route` method on `AgenticHeadlessController`. This exercises
    the controller instance methods themselves -- auth guard, JSON body
    parsing, and response shape together -- the way Odoo's HTTP dispatcher
    actually calls them, just without the werkzeug/WSGI transport hop.
    """

    def setUp(self):
        super().setUp()
        self.controller = AgenticHeadlessController()

        self.request_stub = self._make_request_stub()
        patcher = patch.object(agentic_main, "request", self.request_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Deterministic env regardless of dev-compose's real API key.
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _make_request_stub(self, body=None, path="/agentic/v1/test", headers=None):
        class _RequestStub:
            @staticmethod
            def redirect(location, code=303):
                return Response(status=code, headers=[("Location", location)])

        stub = _RequestStub()
        stub.env = self.env
        stub.httprequest = _HttpRequestStub(body=body, path=path, headers=headers)
        stub.params = {}
        return stub

    def _set_request(self, body=None, path="/agentic/v1/test", headers=None):
        self.request_stub.httprequest = _HttpRequestStub(body=body, path=path, headers=headers)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _body(self, response):
        self.assertIsInstance(response, Response)
        return json.loads(response.get_data(as_text=True))

    def _redirect_params(self, response):
        """Decode a `redirect_mobile_approvals(...)` response's query string
        back into a dict, mirroring how a real browser would re-GET
        `/agentic/ui/approvals?...` after following the 303."""
        self.assertIsInstance(response, Response)
        self.assertEqual(response.status_code, 303)
        location = response.headers["Location"]
        path, _, query = location.partition("?")
        self.assertEqual(path, "/agentic/ui/approvals")
        return path, {key: value[0] for key, value in parse_qs(query).items()}


@tagged("agentic_headless", "post_install", "-at_install")
class TestHealthDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/health` is `auth="public"` with no bearer-token guard at
    all -- the one route where dispatch should succeed with zero headers."""

    def test_health_returns_ok_without_any_auth(self):
        response = self.controller.health()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["service"], "agentic_headless")
        self.assertEqual(body["database"], self.env.cr.dbname)


@tagged("agentic_headless", "post_install", "-at_install")
class TestCapabilitiesDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/capabilities` calls require_api_key() as its very first
    line -- this pins that the guard actually short-circuits the handler
    before it builds the (expensive) capabilities payload, and that a valid
    token reaches the real response-building code path."""

    def test_no_key_configured_returns_503(self):
        # Neither AGENTIC_HEADLESS_API_KEY nor _KEYS set: the deployment
        # itself is unconfigured, not just this caller.
        response = self.controller.capabilities()
        body = self._body(response)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "api_key_not_configured")

    def test_wrong_token_returns_401(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self._set_request(headers={"Authorization": "Bearer wrong-key"})
        response = self.controller.capabilities()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_valid_token_returns_full_capabilities_payload(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self._set_request(headers={"Authorization": "Bearer correct-key"})
        response = self.controller.capabilities()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["service"]["name"], "agentic_headless")
        self.assertIn("allowed_operations", body)
        self.assertIn("permission_profiles", body)
        self.assertEqual(body["permission_profiles"]["mode"], "header")

    def test_key_bound_mode_locks_profile_regardless_of_header(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive"
        self._set_request(headers={
            "Authorization": "Bearer k1",
            "X-Agentic-Profile": "admin",
        })
        response = self.controller.capabilities()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["permission_profiles"]["mode"], "key_bound")
        self.assertEqual(body["permission_profiles"]["active_profile"], "executive")


@tagged("agentic_headless", "post_install", "-at_install")
class TestSchemaDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/schema` chains auth -> body parsing -> model lookup ->
    fields_get in a single handler; this pins each rejection point actually
    fires from the real method rather than from calling read_json()/
    get_model() in isolation."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None):
        self._set_request(body=body, headers={"Authorization": "Bearer correct-key"})

    def test_missing_auth_returns_401_before_body_is_read(self):
        self._set_request(body={"model": "res.partner"})
        response = self.controller.schema()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_model_field_returns_400(self):
        self._authed_request(body={})
        response = self.controller.schema()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_model")

    def test_unknown_model_returns_404(self):
        self._authed_request(body={"model": "no.such.model"})
        response = self.controller.schema()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_model")

    def test_known_model_returns_field_definitions(self):
        self._authed_request(body={"model": "res.partner", "fields": ["name", "email"]})
        response = self.controller.schema()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "res.partner")
        self.assertIn("name", body["fields"])
        self.assertIn("email", body["fields"])
        self.assertEqual(body["fields"]["name"]["type"], "char")


@tagged("agentic_headless", "post_install", "-at_install")
class TestCreateDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/create` (AH-0162): the write-path counterpart to
    TestSchemaDispatch -- auth -> profile enforcement -> model lookup ->
    values validation -> apply_create_company_default -> model.create(),
    exercised through the bound route method itself, not the individual
    helpers in isolation (AH-0161's follow-up: "extend test_controller_
    dispatch.py to more write-path routes now that the pattern exists")."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner", "values": {"name": "Acme"}})
        response = self.controller.create()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_executive_profile_is_blocked_from_create(self):
        self._authed_request(
            body={"model": "res.partner", "values": {"name": "Acme"}},
            headers={"X-Agentic-Profile": "executive"},
        )
        response = self.controller.create()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "operation_not_permitted_for_profile")

    def test_unknown_model_returns_404(self):
        self._authed_request(body={"model": "no.such.model", "values": {}})
        response = self.controller.create()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_model")

    def test_missing_values_returns_400(self):
        self._authed_request(body={"model": "res.partner"})
        response = self.controller.create()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_values")

    def test_admin_profile_creates_record_with_company_default_applied(self):
        self._authed_request(body={"model": "res.partner", "values": {"name": "AH-0162 Dispatch Test Co"}})
        response = self.controller.create()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["display_name"], "AH-0162 Dispatch Test Co")
        record = self.env["res.partner"].browse(body["id"])
        self.assertTrue(record.exists())
        self.assertEqual(record.company_id, self.env.company)


@tagged("agentic_headless", "post_install", "-at_install")
class TestWriteDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/write` (AH-0162): auth -> profile enforcement -> model
    lookup -> ids/values validation -> foreign_company_records cross-company
    guard -> records.write(), exercised through the bound route method."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self.partner = self.env["res.partner"].create({"name": "AH-0162 Write Target"})

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner", "ids": [self.partner.id], "values": {"name": "x"}})
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_executive_profile_is_blocked_from_write(self):
        self._authed_request(
            body={"model": "res.partner", "ids": [self.partner.id], "values": {"name": "x"}},
            headers={"X-Agentic-Profile": "executive"},
        )
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "operation_not_permitted_for_profile")

    def test_invalid_ids_returns_400(self):
        self._authed_request(body={"model": "res.partner", "ids": "not-a-list", "values": {"name": "x"}})
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_ids")

    def test_invalid_values_returns_400(self):
        self._authed_request(body={"model": "res.partner", "ids": [self.partner.id], "values": "not-a-dict"})
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_values")

    def test_cross_company_write_is_blocked_without_all_companies_flag(self):
        other_company = self.env["res.company"].create({"name": "AH-0162 Other Co"})
        self.partner.write({"company_id": other_company.id})
        self._authed_request(body={
            "model": "res.partner",
            "ids": [self.partner.id],
            "values": {"name": "should-not-apply"},
        })
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "cross_company_write_blocked")
        self.assertEqual(self.partner.name, "AH-0162 Write Target")

    def test_cross_company_write_succeeds_with_all_companies_flag(self):
        other_company = self.env["res.company"].create({"name": "AH-0162 Other Co 2"})
        self.partner.write({"company_id": other_company.id})
        self._authed_request(body={
            "model": "res.partner",
            "ids": [self.partner.id],
            "values": {"name": "renamed-cross-company"},
            "all_companies": True,
        })
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["updated"], 1)
        self.assertEqual(self.partner.name, "renamed-cross-company")

    def test_same_company_write_succeeds(self):
        self._authed_request(body={
            "model": "res.partner",
            "ids": [self.partner.id],
            "values": {"name": "renamed-same-company"},
        })
        response = self.controller.write()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["updated"], 1)


@tagged("agentic_headless", "post_install", "-at_install")
class TestExecutePlanDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/execute_plan` (AH-0163): the one write-path route named
    by AH-0161/AH-0162's follow-up notes as still uncovered at the dispatch
    level. Chains approved-flag check -> normalize_execution_operations ->
    classify_operations_risk -> enforce_profile -> durable-approval gating ->
    validate_approval_reference -> execute_operation inside a savepoint,
    exercised through the bound route method itself."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self.partner = self.env["res.partner"].create({"name": "AH-0163 Execute Plan Target"})

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _write_operations(self, name="renamed-by-plan"):
        return [{
            "operation": "write",
            "payload": {"model": "res.partner", "ids": [self.partner.id], "values": {"name": name}},
        }]

    def _create_approved_reference(self, operations):
        normalized, error = agentic_main.normalize_execution_operations(operations)
        self.assertIsNone(error)
        approval = self.env["agentic.approval.request"].create({
            "status": "approved",
            "plan_json": json.dumps({"operations": operations}),
            "normalized_operations_json": json.dumps(normalized, default=str),
        })
        return approval

    def test_missing_auth_returns_401(self):
        self._set_request(body={
            "approved": True,
            "approval_reference": "",
            "plan": {"operations": self._write_operations()},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_not_approved_returns_403(self):
        self._authed_request(body={
            "approved": False,
            "approval_reference": "",
            "plan": {"operations": self._write_operations()},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "approval_required")

    def test_low_risk_search_read_executes_without_durable_reference(self):
        self._authed_request(body={
            "approved": True,
            "approval_reference": "",
            "plan": {"operations": [{
                "operation": "search_read",
                "payload": {"model": "res.partner", "domain": [["id", "=", self.partner.id]]},
            }]},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["executed_count"], 1)
        self.assertEqual(body["results"][0]["count"], 1)

    def test_medium_risk_write_without_durable_reference_returns_403(self):
        self._authed_request(body={
            "approved": True,
            "approval_reference": "",
            "plan": {"operations": self._write_operations()},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "durable_approval_required")
        self.assertEqual(self.partner.name, "AH-0163 Execute Plan Target")

    def test_unknown_approval_reference_returns_404(self):
        self._authed_request(body={
            "approved": True,
            "approval_reference": "AHR-999999",
            "plan": {"operations": self._write_operations()},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "approval_reference_unknown")

    def test_mismatched_approval_reference_returns_403(self):
        approval = self._create_approved_reference(self._write_operations(name="approved-name"))
        self._authed_request(body={
            "approved": True,
            "approval_reference": approval.approval_reference,
            "plan": {"operations": self._write_operations(name="different-name")},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "approval_reference_plan_mismatch")
        self.assertEqual(self.partner.name, "AH-0163 Execute Plan Target")

    def test_valid_approved_reference_executes_and_marks_consumed(self):
        operations = self._write_operations(name="renamed-via-approved-plan")
        approval = self._create_approved_reference(operations)
        self._authed_request(body={
            "approved": True,
            "approval_reference": approval.approval_reference,
            "plan": {"operations": operations},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["executed_count"], 1)
        self.assertEqual(self.partner.name, "renamed-via-approved-plan")
        self.assertEqual(approval.status, "consumed")
        self.assertTrue(approval.execution_result_json)

    def test_execution_error_rolls_back_prior_operations_in_same_plan(self):
        operations = [
            {
                "operation": "create",
                "payload": {"model": "res.partner", "values": {"name": "AH-0163 Rollback Candidate"}},
            },
            {
                "operation": "write",
                "payload": {"model": "res.partner", "ids": ["not-an-int"], "values": {"name": "x"}},
            },
        ]
        approval = self._create_approved_reference(operations)
        self._authed_request(body={
            "approved": True,
            "approval_reference": approval.approval_reference,
            "plan": {"operations": operations},
        })
        response = self.controller.execute_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_ids")
        self.assertFalse(
            self.env["res.partner"].search([("name", "=", "AH-0163 Rollback Candidate")]),
            "the create from operation 0 must be rolled back when operation 1 raises inside the savepoint",
        )
        self.assertEqual(approval.status, "approved", "consumption must not happen when execution raises")


@tagged("agentic_headless", "post_install", "-at_install")
class TestModuleInstallDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/module_install` (AH-0164): admin-only, approval-gated
    write route that AH-0161/.../AH-0163's dispatch sweep never covered --
    `test_module_install_guard.py`/`test_module_install_status.py` only
    exercise the `agentic.approval.request` model methods directly. Uses
    `hr`, deliberately distinct from `mrp`/`purchase` (which module_gap_check
    coverage in AH-0130/AH-0131/AH-0134 relies on staying uninstalled), so
    this test can't accidentally interact with that coverage."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        os.environ.pop("AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL", None)
        self.addCleanup(lambda: os.environ.pop("AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL", None))

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"modules": ["hr"]})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_ops_profile_is_blocked_from_module_install(self):
        self._authed_request(body={"modules": ["hr"]}, headers={"X-Agentic-Profile": "ops"})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "operation_not_permitted_for_profile")

    def test_missing_modules_returns_400(self):
        self._authed_request(body={})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_modules")

    def test_unknown_module_returns_404(self):
        self._authed_request(body={"modules": ["no_such_module_xyz"]})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_module")

    def test_already_installed_module_short_circuits(self):
        self._authed_request(body={"modules": ["base"]})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "already_installed")

    def test_gap_module_without_approval_submits_for_approval(self):
        self._authed_request(body={"modules": ["hr"]})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(body["status"], "submitted_for_approval")
        self.assertEqual(body["gap_modules"], ["hr"])
        reference = body["approval_request"]["approval_reference"]
        approval = self.env["agentic.approval.request"].search([("approval_reference", "=", reference)])
        self.assertEqual(approval.status, "pending")
        self.assertEqual(approval.risk, "high")

    def test_approved_reference_without_env_flag_reports_execution_disabled(self):
        self._authed_request(body={"modules": ["hr"]})
        submit_response = self.controller.module_install()
        reference = self._body(submit_response)["approval_request"]["approval_reference"]
        approval = self.env["agentic.approval.request"].search([("approval_reference", "=", reference)])
        approval.write({"status": "approved"})

        self._authed_request(body={"modules": ["hr"], "approved": True, "approval_reference": reference})
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["status"], "approved_execution_disabled")
        self.assertEqual(approval.status, "approved", "must stay approved, not consumed, when the env flag is unset")

    def test_dry_run_previews_without_touching_module_state_or_env_flag(self):
        """AH-0180: dry_run=true on the approved execution call must preview the install
        (same validation path as a real execution) without ever calling
        button_immediate_install(), scheduling an ir.cron job, consuming the approval, or
        requiring AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL to be set -- this is the one branch
        of module_install that is safe to exercise end-to-end against the real shared dev
        DB, since AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL stays unset for this whole test."""
        self.assertIsNone(
            os.environ.get("AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL"),
            "setUp must not have the env flag set for this test to prove dry_run ignores it",
        )
        self._authed_request(body={"modules": ["hr"]})
        submit_response = self.controller.module_install()
        reference = self._body(submit_response)["approval_request"]["approval_reference"]
        approval = self.env["agentic.approval.request"].search([("approval_reference", "=", reference)])
        approval.write({"status": "approved"})

        hr_module = self.env["ir.module.module"].sudo().search([("name", "=", "hr")], limit=1)
        state_before = hr_module.state

        self._authed_request(body={
            "modules": ["hr"],
            "approved": True,
            "approval_reference": reference,
            "dry_run": True,
        })
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["status"], "dry_run")
        self.assertEqual(body["preview"]["would_install"], ["hr"])
        self.assertEqual(body["preview"]["states_before"], {"hr": state_before})
        self.assertEqual(approval.status, "approved", "dry_run must not consume the approval")
        hr_module.invalidate_recordset()
        self.assertEqual(hr_module.state, state_before, "dry_run must not change module state")

    def test_dry_run_still_requires_a_valid_approved_reference(self):
        self._authed_request(body={"modules": ["hr"]})
        submit_response = self.controller.module_install()
        reference = self._body(submit_response)["approval_request"]["approval_reference"]

        self._authed_request(body={
            "modules": ["hr"],
            "approved": True,
            "approval_reference": reference,
            "dry_run": True,
        })
        response = self.controller.module_install()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "approval_reference_not_approved")


@tagged("agentic_headless", "post_install", "-at_install")
class TestPruneAuditLogsDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/prune_audit_logs` (AH-0164's follow-up): the other
    admin-only, approval-gated write route the dispatch sweep never
    covered. `test_prune_audit_logs_guard.py`/`test_prune_audit_logs_execute_guard.py`
    only exercise `validate_approval_reference()`/`action_execute_prune_audit_logs()`
    directly, never the bound route -- and neither ever reaches the "pruned"
    success branch, since the model-level guard test deliberately avoids a
    real deletion. TransactionCase rolls back after every test, so exercising
    the real delete here is safe and closes that last gap.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _make_expired_log(self, days_ago):
        log = self.env["agentic.request.log"].create({
            "name": "Old test log",
            "endpoint": "/agentic/v1/test",
            "method": "POST",
            "status_code": 200,
            "ok": True,
            "authenticated": True,
        })
        self.env.cr.execute(
            "UPDATE agentic_request_log SET create_date = now() - interval %s WHERE id = %s",
            (f"{days_ago} days", log.id),
        )
        return log

    def test_missing_auth_returns_401(self):
        self._set_request(body={"retention_days": 90})
        response = self.controller.prune_audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_ops_profile_is_blocked_from_prune_audit_logs(self):
        self._authed_request(body={"retention_days": 90}, headers={"X-Agentic-Profile": "ops"})
        response = self.controller.prune_audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "operation_not_permitted_for_profile")

    def test_no_expired_logs_returns_nothing_to_prune(self):
        self._authed_request(body={"retention_days": 3650})
        response = self.controller.prune_audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "nothing_to_prune")
        self.assertEqual(body["expired_count"], 0)

    def _expired_count(self, retention_days):
        cutoff = odoo_fields.Datetime.now() - timedelta(days=retention_days)
        cutoff_string = odoo_fields.Datetime.to_string(cutoff)
        return self.env["agentic.request.log"].search_count([("create_date", "<", cutoff_string)])

    def test_expired_logs_without_approval_submit_for_approval(self):
        # Baseline counted before adding fixtures: a long-lived dev database
        # can already carry real >90-day-old rows from prior live HTTP smoke
        # tests, so asserting an exact total (rather than the delta this test
        # actually introduces) is flaky across repeated local runs.
        baseline = self._expired_count(90)
        self._make_expired_log(100)
        self._make_expired_log(200)
        self._authed_request(body={"retention_days": 90})
        response = self.controller.prune_audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(body["status"], "submitted_for_approval")
        self.assertEqual(body["expired_count"], baseline + 2)
        reference = body["approval_request"]["approval_reference"]
        approval = self.env["agentic.approval.request"].search([("approval_reference", "=", reference)])
        self.assertEqual(approval.status, "pending")
        self.assertEqual(approval.risk, "high")

    def test_approved_reference_prunes_and_consumes_approval(self):
        baseline = self._expired_count(90)
        self._make_expired_log(100)
        self._make_expired_log(200)
        self._authed_request(body={"retention_days": 90})
        submit_response = self.controller.prune_audit_logs()
        reference = self._body(submit_response)["approval_request"]["approval_reference"]
        approval = self.env["agentic.approval.request"].search([("approval_reference", "=", reference)])
        approval.write({"status": "approved"})

        self._authed_request(body={"retention_days": 90, "approved": True, "approval_reference": reference})
        response = self.controller.prune_audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "pruned")
        self.assertEqual(body["deleted_count"], baseline + 2)
        self.assertEqual(approval.status, "consumed")
        self.assertIn("deleted_count", approval.execution_result_json)


@tagged("agentic_headless", "post_install", "-at_install")
class TestNlSearchDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/nl_search` (AH-0165's follow-up): a comprehension
    endpoint with company-scope branching that, unlike the write-path
    routes covered by AH-0157/0161-0165, had only ever been exercised via
    `parse_nl_search_query()` unit tests and live HTTP smoke -- never
    through the bound route, and never with a cross-company fixture proving
    the company-scope guard actually hides/reveals results end-to-end.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"query": "customers"})
        response = self.controller.nl_search()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_query_returns_400(self):
        self._authed_request(body={})
        response = self.controller.nl_search()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "query_required")

    def test_query_returns_matching_customer(self):
        self.env["res.partner"].create({
            "name": "AH0166NlSearchCustomer",
            "customer_rank": 1,
        })
        self._authed_request(body={"query": "customers named AH0166NlSearchCustomer"})
        response = self.controller.nl_search()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "res.partner")
        names = [r["name"] for r in body["results"]]
        self.assertIn("AH0166NlSearchCustomer", names)

    def test_foreign_company_customer_hidden_by_default_visible_with_all_companies(self):
        other_company = self.env["res.company"].create({"name": "AH-0166 Foreign Co"})
        self.env["res.partner"].create({
            "name": "AH0166ForeignCustomer",
            "customer_rank": 1,
            "company_id": other_company.id,
        })

        self._authed_request(body={"query": "customers named AH0166ForeignCustomer"})
        response = self.controller.nl_search()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scope"]["company_scoped"])
        names = [r["name"] for r in body["results"]]
        self.assertNotIn("AH0166ForeignCustomer", names, "foreign-company record must not leak into default scope")

        self._authed_request(body={"query": "customers named AH0166ForeignCustomer", "all_companies": True})
        response = self.controller.nl_search()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        names = [r["name"] for r in body["results"]]
        self.assertIn("AH0166ForeignCustomer", names)


@tagged("agentic_headless", "post_install", "-at_install")
class TestEntitySummaryDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/entity_summary` (AH-0165's follow-up), the other
    comprehension endpoint with company-scope branching flagged as
    helper-tested but never route-tested. The record-leak guard (a
    cross-company record must report `not_found`, not its data) had never
    been proven through the actual bound route before this.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner", "id": 1})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_model_returns_400(self):
        self._authed_request(body={"id": 1})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "model_required")

    def test_missing_id_returns_400(self):
        self._authed_request(body={"model": "res.partner"})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "id_required")

    def test_unknown_model_returns_404(self):
        self._authed_request(body={"model": "not.a.real.model", "id": 1})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "model_not_found")

    def test_record_not_found_returns_404(self):
        self._authed_request(body={"model": "res.partner", "id": 999999999})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_successful_summary_via_alias(self):
        partner = self.env["res.partner"].create({"name": "AH0166 Entity Summary Customer"})
        self._authed_request(body={"model": "customer", "id": partner.id})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "res.partner")
        self.assertEqual(body["record"]["name"], "AH0166 Entity Summary Customer")

    def test_foreign_company_record_reports_not_found_and_is_visible_with_company_id(self):
        other_company = self.env["res.company"].create({"name": "AH-0166 Entity Summary Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH0166 Foreign Entity Summary Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={"model": "res.partner", "id": partner.id})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404, "foreign-company record must not leak into default scope")
        self.assertEqual(body["error"]["code"], "not_found")

        self._authed_request(body={"model": "res.partner", "id": partner.id, "company_id": other_company.id})
        response = self.controller.entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["record"]["name"], "AH0166 Foreign Entity Summary Customer")


@tagged("agentic_headless", "post_install", "-at_install")
class TestBusinessSnapshotDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/business_snapshot` (AH-0167, picking up AH-0166's named
    follow-up: the same company-scope-leak dispatch pattern extended to
    `business_snapshot`/`business_events`/`batch_entity_summary`, which were
    still only helper-tested via `model_snapshot()`/`resolve_company_scope()`
    unit tests, never through the bound route with a real cross-company
    fixture.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_erp_surface(self):
        self._authed_request(body={})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        surface_models = [item["model"] for item in body["erp_surface"]]
        self.assertIn("crm.lead", surface_models)

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        other_company = self.env["res.company"].create({"name": "AH-0167 Snapshot Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0167 Foreign Snapshot Lead",
            "company_id": other_company.id,
        })

        self._authed_request(body={})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        crm_surface = next(item for item in body["erp_surface"] if item["model"] == "crm.lead")
        self.assertTrue(crm_surface["company_scoped"])
        sample_names = [row.get("name") for row in crm_surface["sample"]]
        self.assertNotIn(
            "AH0167 Foreign Snapshot Lead",
            sample_names,
            "foreign-company record must not leak into the default-scope sample",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        crm_surface = next(item for item in body["erp_surface"] if item["model"] == "crm.lead")
        self.assertFalse(crm_surface["company_scoped"])
        sample_names = [row.get("name") for row in crm_surface["sample"]]
        self.assertIn("AH0167 Foreign Snapshot Lead", sample_names)

    def test_malformed_company_cursor_returns_400(self):
        # Every endpoint in `COMPANY_SCOPED_READ_ENDPOINTS` resolves scope via
        # `resolve_company_scope()`, which has accepted `company_cursor` since
        # AH-0179. The MCP dispatch suite (`scripts/test-mcp-server.mjs`,
        # AH-0214/AH-0215/AH-0216/AH-0217) proved live, over HTTP, that a
        # bogus cursor on each of the 16 scoped tools surfaces
        # `invalid_company_cursor` rather than a hollow success. But none of
        # the native Python `TransactionCase` dispatch classes for those same
        # 16 endpoints exercised a malformed cursor string directly at the
        # bound-route level — `TestSwitchCompanyDispatch` only covers a
        # well-formed cursor replayed with the wrong bearer token (still
        # `invalid_company_cursor`, but via signature mismatch, not base64/
        # format corruption), and `TestDiffSummaryDispatch` only covers
        # well-formed cursors. This closes that specific native-coverage gap
        # for `business_snapshot`, the first and simplest endpoint on the
        # list (no required fields beyond auth).
        self._authed_request(body={"company_cursor": "not-a-real-cursor"})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_company_cursor")


@tagged("agentic_headless", "post_install", "-at_install")
class TestBusinessEventsDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/business_events` (AH-0167), the third comprehension
    endpoint AH-0166's follow-up named as still helper-tested-only for
    company scoping.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.business_events()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_events(self):
        self._authed_request(body={})
        response = self.controller.business_events()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("events", body)

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        other_company = self.env["res.company"].create({"name": "AH-0167 Events Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0167 Foreign Events Lead",
            "company_id": other_company.id,
        })

        self._authed_request(body={})
        response = self.controller.business_events()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        names = [event.get("record_name") for event in body["events"]]
        self.assertNotIn(
            "AH0167 Foreign Events Lead",
            names,
            "foreign-company record must not leak into the default-scope event feed",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.business_events()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        names = [event.get("record_name") for event in body["events"]]
        self.assertIn("AH0167 Foreign Events Lead", names)


@tagged("agentic_headless", "post_install", "-at_install")
class TestEventsStreamDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/events/stream` (AH-0183) -- `business_events`'s SSE
    sibling over the same `BUSINESS_EVENT_MODEL_CATALOG`, which never grew
    the `company_id`/`all_companies`/`company_cursor` scoping AH-0140/AH-0179
    gave the batch endpoint. Every poll aggregated events across every
    company until now. `events_stream` is `type="http"` with query-string
    kwargs rather than a JSON body, so `_authed_request` here only sets
    auth headers; scope params are passed as direct keyword arguments the
    way Odoo's dispatcher would supply them from the query string. Uses
    `max_polls=1` throughout so the generator completes without the
    `poll_interval` sleep (only `poll_num > 0` sleeps).
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body={}, headers=merged_headers)

    def _stream_text(self, response):
        self.assertIsInstance(response, Response)
        return response.get_data(as_text=True)

    def test_missing_auth_returns_401_json_not_sse(self):
        self._set_request(body={})
        response = self.controller.events_stream(max_polls=1)
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_invalid_company_id_returns_error_before_streaming(self):
        self._authed_request()
        response = self.controller.events_stream(max_polls=1, company_id="not-a-number")
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_company_id")

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        other_company = self.env["res.company"].create({"name": "AH-0183 Stream Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0183 Foreign Stream Lead",
            "company_id": other_company.id,
        })

        self._authed_request()
        response = self.controller.events_stream(max_polls=1)
        text = self._stream_text(response)
        self.assertNotIn(
            "AH0183 Foreign Stream Lead",
            text,
            "foreign-company record must not leak into the default-scope event stream",
        )

        self._authed_request()
        response = self.controller.events_stream(max_polls=1, all_companies="true")
        text = self._stream_text(response)
        self.assertIn("AH0183 Foreign Stream Lead", text)

    def test_connected_event_reports_company_scope(self):
        self._authed_request()
        response = self.controller.events_stream(max_polls=1)
        text = self._stream_text(response)
        self.assertIn("event: connected", text)
        connected_line = next(
            line for line in text.split("\n") if line.startswith("data: ") and '"company_scope"' in line
        )
        payload = json.loads(connected_line[len("data: "):])
        self.assertTrue(payload["company_scope"]["scoped"])
        self.assertEqual(payload["company_scope"]["company_id"], self.env.company.id)


@tagged("agentic_headless", "post_install", "-at_install")
class TestBatchEntitySummaryDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/batch_entity_summary` (AH-0167), the last of the three
    comprehension endpoints AH-0166 flagged as company-scoped but only
    helper-tested (its per-entity company-scope branch reuses the same
    guard as `entity_summary`, but had never been proven end-to-end through
    the bound route with a batch payload).
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"entities": [{"model": "res.partner", "id": 1}]})
        response = self.controller.batch_entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_entities_returns_400(self):
        self._authed_request(body={})
        response = self.controller.batch_entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "entities_required")

    def test_mixed_batch_reports_per_index_ok_and_errors(self):
        partner = self.env["res.partner"].create({"name": "AH0167 Batch Customer"})
        self._authed_request(body={
            "entities": [
                {"model": "customer", "id": partner.id},
                {"model": "res.partner", "id": 999999999},
                {"model": "not.a.real.model", "id": 1},
            ],
        })
        response = self.controller.batch_entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["ok_count"], 1)
        self.assertEqual(body["error_count"], 2)
        self.assertTrue(body["results"][0]["ok"])
        self.assertEqual(body["results"][0]["record"]["name"], "AH0167 Batch Customer")
        self.assertFalse(body["results"][1]["ok"])
        self.assertEqual(body["results"][1]["error"], "not_found")
        self.assertFalse(body["results"][2]["ok"])
        self.assertEqual(body["results"][2]["error"], "model_not_found")

    def test_foreign_company_record_reports_not_found_and_is_visible_with_company_id(self):
        other_company = self.env["res.company"].create({"name": "AH-0167 Batch Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH0167 Foreign Batch Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={"entities": [{"model": "res.partner", "id": partner.id}]})
        response = self.controller.batch_entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(body["results"][0]["ok"])
        self.assertEqual(
            body["results"][0]["error"],
            "not_found",
            "foreign-company record must not leak into the default-scope batch result",
        )

        self._authed_request(body={
            "entities": [{"model": "res.partner", "id": partner.id}],
            "company_id": other_company.id,
        })
        response = self.controller.batch_entity_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["results"][0]["ok"])
        self.assertEqual(body["results"][0]["record"]["name"], "AH0167 Foreign Batch Customer")


@tagged("agentic_headless", "post_install", "-at_install")
class TestBusinessCockpitDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/business_cockpit` (AH-0168), the next named gap from
    AH-0167's follow-up: company-scoped comprehension endpoints proven only
    at the `resolve_company_scope()`/`cockpit_pipeline()` helper level, never
    through the bound route with a real cross-company fixture.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.business_cockpit()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_pipeline(self):
        self._authed_request(body={})
        response = self.controller.business_cockpit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("pipeline", body["cockpit"])

    def test_foreign_company_opportunity_hidden_by_default_visible_with_all_companies(self):
        other_company = self.env["res.company"].create({"name": "AH-0168 Cockpit Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0168 Foreign Cockpit Opportunity",
            "company_id": other_company.id,
            "expected_revenue": 12345,
        })

        self._authed_request(body={})
        response = self.controller.business_cockpit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        pipeline = body["cockpit"]["pipeline"]
        self.assertTrue(pipeline["company_scoped"])
        sample_names = [row.get("name") for row in pipeline["top_opportunities"]]
        self.assertNotIn(
            "AH0168 Foreign Cockpit Opportunity",
            sample_names,
            "foreign-company opportunity must not leak into the default-scope pipeline sample",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.business_cockpit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        pipeline = body["cockpit"]["pipeline"]
        self.assertFalse(pipeline["company_scoped"])
        sample_names = [row.get("name") for row in pipeline["top_opportunities"]]
        self.assertIn("AH0168 Foreign Cockpit Opportunity", sample_names)


@tagged("agentic_headless", "post_install", "-at_install")
class TestAuditLogsDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/audit_logs` (AH-0168). `agentic.request.log` carries no
    `company_id` of its own (AH-0149 made the deliberate call that exact
    scoping isn't possible for it — it records API calls, not business
    records), but AH-0182 extended `audit_query`'s best-effort
    `_audit_query_log_in_company_scope` scoping (payload/response record-id
    matching) to this plain listing endpoint too, closing the gap AH-0181's
    follow-up named. Covers auth guard, baseline shape, the ``endpoint``
    filter, and the same company-scope fail-open/exclusion behavior proven
    for `audit_query` in `TestAuditQueryDispatch`.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_logs(self):
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/health",
            "method": "GET",
            "operation": "health",
            "status_code": 200,
            "ok": True,
        })

        self._authed_request(body={})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertGreaterEqual(body["count"], 1)

    def test_endpoint_filter_excludes_non_matching_logs(self):
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/AH0168-alpha",
            "method": "GET",
            "operation": "test",
            "status_code": 200,
            "ok": True,
        })
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/AH0168-beta",
            "method": "GET",
            "operation": "test",
            "status_code": 200,
            "ok": True,
        })

        self._authed_request(body={"endpoint": "/agentic/v1/AH0168-alpha"})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        endpoints = [log["endpoint"] for log in body["logs"]]
        self.assertIn("/agentic/v1/AH0168-alpha", endpoints)
        self.assertNotIn("/agentic/v1/AH0168-beta", endpoints)

    def _log_write_event(self, model_name, record_id):
        return self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/write",
            "method": "POST",
            "operation": "write",
            "model_name": model_name,
            "status_code": 200,
            "ok": True,
            "authenticated": True,
            "payload_json": json.dumps({"model": model_name, "id": record_id, "values": {"name": "Renamed"}}),
            "response_json": json.dumps({"ok": True, "result": True}),
        })

    def test_default_scope_is_active_company_even_with_a_single_company(self):
        self._authed_request(body={})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        self.assertTrue(body["company_scope"]["scoped"])
        self.assertEqual(body["company_scope"]["company_id"], self.env.company.id)

        self._authed_request(body={"all_companies": True})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(body["company_scoped"])
        self.assertFalse(body["company_scope"]["scoped"])

    def test_log_with_no_identifiable_id_passes_through_scoped_query(self):
        other_company = self.env["res.company"].create({"name": "AH-0182 AuditLogs Foreign Co"})
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/health",
            "method": "GET",
            "operation": "health",
            "status_code": 200,
            "ok": True,
        })

        self._authed_request(body={"company_id": other_company.id})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        operations = [log["operation"] for log in body["logs"]]
        self.assertIn("health", operations, "logs with no identifiable record id must fail-open into scope")

    def test_foreign_company_write_log_is_excluded_unless_scoped_to_its_company(self):
        other_company = self.env["res.company"].create({"name": "AH-0182 AuditLogs Foreign Co 2"})
        partner = self.env["res.partner"].create({
            "name": "AH0182 Foreign AuditLogs Customer",
            "company_id": other_company.id,
        })
        foreign_log = self._log_write_event("res.partner", partner.id)

        self._authed_request(body={"limit": 100, "company_id": self.env.company.id})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        returned_ids = [log["id"] for log in body["logs"]]
        self.assertNotIn(
            foreign_log.id,
            returned_ids,
            "a write against a foreign-company record must not leak into this company's scope",
        )

        self._authed_request(body={"limit": 100, "company_id": other_company.id})
        response = self.controller.audit_logs()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        returned_ids = [log["id"] for log in body["logs"]]
        self.assertIn(foreign_log.id, returned_ids)


@tagged("agentic_headless", "post_install", "-at_install")
class TestAuditQueryDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/audit_query` (introduced alongside AH-0177/AH-0180's
    company-scope work via `resolve_company_scope()` + the dedicated
    `_audit_query_log_in_company_scope()` best-effort helper). Despite being
    listed in `COMPANY_SCOPED_READ_ENDPOINTS` and having its own id-extraction
    helper (`_audit_query_extract_ids`), this endpoint had zero dispatch-level
    test coverage before AH-0181 — unlike every one of its ten siblings in
    that list, which each have a dedicated `TestXDispatch` class. Covers the
    auth guard, the `query` requirement, basic NL parsing end to end through
    the bound route, and the best-effort company-scope filtering itself
    (mirroring `TestEntityTimelineDispatch`'s foreign-company fixture, since
    `_audit_query_log_in_company_scope` reuses the same payload/response
    id-matching idea as `entity_timeline`).
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _log_write_event(self, model_name, record_id):
        return self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/write",
            "method": "POST",
            "operation": "write",
            "model_name": model_name,
            "status_code": 200,
            "ok": True,
            "authenticated": True,
            "payload_json": json.dumps({"model": model_name, "id": record_id, "values": {"name": "Renamed"}}),
            "response_json": json.dumps({"ok": True, "result": True}),
        })

    def test_missing_auth_returns_401(self):
        self._set_request(body={"query": "failed requests today"})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_query_returns_400(self):
        self._authed_request(body={})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "query_required")

    def test_basic_query_parses_and_returns_matching_logs(self):
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/health",
            "method": "GET",
            "operation": "health",
            "status_code": 500,
            "ok": False,
        })

        self._authed_request(body={"query": "show me failed requests"})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertIn(("ok", "=", False), [tuple(clause) for clause in body["domain_applied"]])
        self.assertIn("status: failed/errored calls only", body["parsed_query"]["filters_applied"])
        self.assertGreaterEqual(body["count"], 1)

    def test_default_scope_is_active_company_even_with_a_single_company(self):
        self._authed_request(body={"query": "today"})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        self.assertTrue(body["company_scope"]["scoped"])
        self.assertEqual(body["company_scope"]["company_id"], self.env.company.id)

        self._authed_request(body={"query": "today", "all_companies": True})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(body["company_scoped"])
        self.assertFalse(body["company_scope"]["scoped"])

    def test_log_with_no_identifiable_id_passes_through_scoped_query(self):
        other_company = self.env["res.company"].create({"name": "AH-0181 AuditQuery Foreign Co"})
        self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/health",
            "method": "GET",
            "operation": "health",
            "status_code": 200,
            "ok": True,
        })

        self._authed_request(body={"query": "all logs", "company_id": other_company.id})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        operations = [log["operation"] for log in body["logs"]]
        self.assertIn("health", operations, "logs with no identifiable record id must fail-open into scope")

    def test_foreign_company_write_log_is_excluded_unless_scoped_to_its_company(self):
        # Use a wide internal_limit window (audit_query fetches limit * 10,
        # capped at 500) rather than asserting on a bare `count`, since the
        # seeded demo DB already carries other "/agentic/v1/write" log rows
        # unrelated to this fixture — count() alone would be flaky.
        other_company = self.env["res.company"].create({"name": "AH-0181 AuditQuery Foreign Co 2"})
        partner = self.env["res.partner"].create({
            "name": "AH0181 Foreign AuditQuery Customer",
            "company_id": other_company.id,
        })
        foreign_log = self._log_write_event("res.partner", partner.id)

        self._authed_request(body={"query": "all write calls", "limit": 100, "company_id": self.env.company.id})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        returned_ids = [log["id"] for log in body["logs"]]
        self.assertNotIn(
            foreign_log.id,
            returned_ids,
            "a write against a foreign-company record must not leak into this company's scope",
        )

        self._authed_request(body={"query": "all write calls", "limit": 100, "company_id": other_company.id})
        response = self.controller.audit_query()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scoped"])
        returned_ids = [log["id"] for log in body["logs"]]
        self.assertIn(foreign_log.id, returned_ids)


@tagged("agentic_headless", "post_install", "-at_install")
class TestAgentContextDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/agent_context` (AH-0169), the first of the five
    remaining company-scoped endpoints AH-0168's own follow-up named:
    `agent_context`, `agent_digest`, `context_primer`, `entity_timeline`,
    `multi_company_readiness`. Its `snapshot.record_counts` bundles the
    same per-domain counts as `business_snapshot`, keyed by
    `ERP_MODEL_CATALOG` domain name (`crm.lead` -> `crm_pipeline`), through
    `resolve_company_scope`.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.agent_context()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_expected_shape(self):
        self._authed_request(body={})
        response = self.controller.agent_context()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("next_since", body)
        self.assertIn("capabilities", body)
        self.assertIn("snapshot", body)
        self.assertIn("approvals", body)
        self.assertIn("events", body)
        self.assertIn("record_counts", body["snapshot"])

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        self._authed_request(body={})
        baseline = self._body(self.controller.agent_context())
        baseline_count = baseline["snapshot"]["record_counts"].get("crm_pipeline", 0)

        other_company = self.env["res.company"].create({"name": "AH-0169 Context Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0169 Foreign Context Lead",
            "company_id": other_company.id,
        })

        self._authed_request(body={})
        response = self.controller.agent_context()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["snapshot"]["record_counts"].get("crm_pipeline", 0),
            baseline_count,
            "foreign-company record must not leak into the default-scope record count",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.agent_context()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["snapshot"]["record_counts"].get("crm_pipeline", 0),
            baseline_count + 1,
        )

    def test_since_cursor_filters_events_and_chains_via_next_since(self):
        self._authed_request(body={})
        first = self._body(self.controller.agent_context())
        self.assertFalse(first["events"]["since_explicit"])

        self._authed_request(body={"since": first["next_since"]})
        second = self._body(self.controller.agent_context())
        self.assertTrue(second["events"]["since_explicit"])
        self.assertEqual(second["events"]["since"], first["next_since"])


class TestAgentDigestDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/agent_digest` (AH-0170), the second of the five
    remaining company-scoped endpoints AH-0168's follow-up named:
    `agent_context` (AH-0169), `agent_digest`, `context_primer`,
    `entity_timeline`, `multi_company_readiness`. Its `metrics` bundle
    reuses the same `cockpit_*` helpers as `business_cockpit`
    (AH-0168), company-scoped through `resolve_company_scope`; the
    `crm.lead`-backed `pipeline_open_count` metric is the cross-company
    probe, mirroring the `crm_pipeline` fixture AH-0169 used for
    `agent_context`.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.agent_digest()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_expected_shape(self):
        self._authed_request(body={})
        response = self.controller.agent_digest()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["period"], "today")
        self.assertEqual(body["period_days"], 1)
        self.assertIn("headline", body)
        self.assertIn("briefing", body)
        self.assertIn("alerts", body)
        self.assertIn("recommendations", body)
        self.assertIn("metrics", body)
        self.assertIn("recent_events", body)
        self.assertIn("pipeline_open_count", body["metrics"])
        self.assertEqual(body["alert_count"], len(body["alerts"]))
        self.assertEqual(
            body["critical_count"] + body["warning_count"] <= body["alert_count"],
            True,
        )

    def test_period_param_variants_set_period_days(self):
        for period, expected_days in (("today", 1), ("week", 7), ("month", 30)):
            self._authed_request(body={"period": period})
            response = self.controller.agent_digest()
            body = self._body(response)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(body["period"], period)
            self.assertEqual(body["period_days"], expected_days)

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        self._authed_request(body={})
        baseline = self._body(self.controller.agent_digest())
        baseline_count = baseline["metrics"].get("pipeline_open_count") or 0

        other_company = self.env["res.company"].create({"name": "AH-0170 Digest Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0170 Foreign Digest Lead",
            "company_id": other_company.id,
            "expected_revenue": 1000.0,
            "probability": 50.0,
        })

        self._authed_request(body={})
        response = self.controller.agent_digest()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["metrics"].get("pipeline_open_count") or 0,
            baseline_count,
            "foreign-company lead must not leak into the default-scope pipeline metric",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.agent_digest()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["metrics"].get("pipeline_open_count") or 0,
            baseline_count + 1,
        )


class TestContextPrimerDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/context_primer` (AH-0171), the third of the five
    remaining company-scoped endpoints AH-0168's follow-up named:
    `agent_context` (AH-0169), `agent_digest` (AH-0170), `context_primer`,
    `entity_timeline`, `multi_company_readiness`. Reimplements
    `agent_context`/`agent_digest`'s logic inline rather than calling
    those endpoints (per AH-0143's note), so its own `snapshot` block is
    the cross-company probe here, mirroring AH-0169's `crm_pipeline`
    fixture on `agent_context` rather than AH-0170's `metrics` fixture
    on `agent_digest` — `context_primer` never surfaces a top-level
    `metrics` block.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.context_primer()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_expected_shape(self):
        self._authed_request(body={})
        response = self.controller.context_primer()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["period"], "today")
        self.assertIn("next_since", body)
        self.assertIn("company_scope", body)
        self.assertIn("capabilities", body)
        self.assertIn("snapshot", body)
        self.assertIn("record_counts", body["snapshot"])
        self.assertIn("events", body)
        self.assertIn("headline", body)
        self.assertIn("briefing", body)
        self.assertIn("alerts", body)
        self.assertIn("recommendations", body)
        self.assertIn("top_approvals", body)
        self.assertIn("top_approval_entities", body)

    def test_period_param_variants_are_echoed(self):
        for period in ("today", "week", "month"):
            self._authed_request(body={"period": period})
            response = self.controller.context_primer()
            body = self._body(response)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(body["period"], period)

    def test_foreign_company_crm_lead_hidden_by_default_visible_with_all_companies(self):
        self._authed_request(body={})
        baseline = self._body(self.controller.context_primer())
        baseline_count = baseline["snapshot"]["record_counts"].get("crm_pipeline", 0)

        other_company = self.env["res.company"].create({"name": "AH-0171 Primer Foreign Co"})
        self.env["crm.lead"].create({
            "name": "AH0171 Foreign Primer Lead",
            "company_id": other_company.id,
        })

        self._authed_request(body={})
        response = self.controller.context_primer()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["snapshot"]["record_counts"].get("crm_pipeline", 0),
            baseline_count,
            "foreign-company record must not leak into the default-scope record count",
        )

        self._authed_request(body={"all_companies": True})
        response = self.controller.context_primer()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["snapshot"]["record_counts"].get("crm_pipeline", 0),
            baseline_count + 1,
        )


class TestEntityTimelineDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/entity_timeline` (AH-0172), the fourth of the five
    company-scoped endpoints AH-0168's follow-up named:
    `agent_context` (AH-0169), `agent_digest` (AH-0170), `context_primer`
    (AH-0171), `entity_timeline`, `multi_company_readiness`. Unlike
    `entity_summary`, `entity_timeline` never validates that the target
    model exists (an unknown model just yields an empty `agentic.request.log`
    filter and a 200 with an empty timeline) — that asymmetry is worth
    pinning down alongside the record-leak guard shared with `entity_summary`.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _log_write_event(self, model_name, record_id):
        return self.env["agentic.request.log"].sudo().create({
            "endpoint": "/agentic/v1/write",
            "method": "POST",
            "operation": "write",
            "model_name": model_name,
            "status_code": 200,
            "ok": True,
            "authenticated": True,
            "payload_json": json.dumps({"model": model_name, "id": record_id, "values": {"name": "Renamed"}}),
            "response_json": json.dumps({"ok": True, "result": True}),
        })

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner", "id": 1})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_model_returns_400(self):
        self._authed_request(body={"id": 1})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "model_required")

    def test_missing_id_returns_400(self):
        self._authed_request(body={"model": "res.partner"})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "id_required")

    def test_unknown_model_returns_ok_with_empty_timeline(self):
        self._authed_request(body={"model": "not.a.real.model", "id": 1})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["timeline"], [])
        self.assertEqual(body["returned"], 0)

    def test_returns_ok_with_matching_timeline_entry(self):
        partner = self.env["res.partner"].create({"name": "AH0172 Timeline Customer"})
        self._log_write_event("res.partner", partner.id)

        self._authed_request(body={"model": "res.partner", "id": partner.id})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "res.partner")
        self.assertEqual(body["id"], partner.id)
        self.assertEqual(body["returned"], 1)
        self.assertEqual(len(body["timeline"]), 1)
        self.assertEqual(body["timeline"][0]["operation"], "write")

    def test_foreign_company_record_reports_not_found_and_is_visible_with_company_id(self):
        other_company = self.env["res.company"].create({"name": "AH-0172 Timeline Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH0172 Foreign Timeline Customer",
            "company_id": other_company.id,
        })
        self._log_write_event("res.partner", partner.id)

        self._authed_request(body={"model": "res.partner", "id": partner.id})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 404, "foreign-company record must not leak its audit timeline")
        self.assertEqual(body["error"]["code"], "not_found")

        self._authed_request(body={"model": "res.partner", "id": partner.id, "company_id": other_company.id})
        response = self.controller.entity_timeline()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["returned"], 1)


class TestMultiCompanyReadinessDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/multi_company_readiness` (AH-0173), the last of the five
    company-scoped endpoints AH-0168's follow-up named: `agent_context`
    (AH-0169), `agent_digest` (AH-0170), `context_primer` (AH-0171),
    `entity_timeline` (AH-0172), `multi_company_readiness`. Unlike the other
    four, this endpoint has no per-request `company_id`/`all_companies`
    scoping of its own to leak-test — it is itself the diagnostic that
    reports on `res.company` count and which `ERP_MODEL_CATALOG` models
    carry `company_id` — so this proves the auth guard, the baseline shape,
    and that `multi_company_active`/`companies.count` actually flip when a
    second `res.company` is created, at the bound-route level for the first
    time.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_returns_ok_with_baseline_shape(self):
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertGreaterEqual(body["companies"]["count"], 1)
        self.assertIsNotNone(body["companies"]["active_company"])
        model_names = [item["model"] for item in body["models"]["details"]]
        self.assertIn("res.partner", model_names)
        crm_lead_check = next(item for item in body["models"]["details"] if item["model"] == "crm.lead")
        self.assertTrue(crm_lead_check["has_company_id"])

    def test_second_company_flips_multi_company_active_and_count(self):
        self._authed_request(body={})
        baseline = self._body(self.controller.multi_company_readiness())
        baseline_count = baseline["companies"]["count"]

        self.env["res.company"].create({"name": "AH-0173 Readiness Second Co"})

        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["companies"]["count"], baseline_count + 1)
        self.assertTrue(body["multi_company_active"])

    def test_lists_company_scoped_read_endpoints(self):
        # AH-0177: `multi_company_readiness` used to claim, unconditionally,
        # that no endpoint accepted a company_id filter — false since
        # AH-0139/AH-0140/AH-0158 wired `resolve_company_scope()` into all
        # eleven comprehension endpoints (AH-0182 added a twelfth: `audit_logs`;
        # AH-0194 added a fourteenth: `watchlist`).
        # Pin the honest list down so a future endpoint that adopts scoping
        # (or a regression that removes it) is caught here rather than only
        # in the stale prose.
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn("nl_search", body["read_endpoints_company_scoped"])
        self.assertIn("entity_summary", body["read_endpoints_company_scoped"])
        self.assertIn("business_snapshot", body["read_endpoints_company_scoped"])
        self.assertIn("audit_logs", body["read_endpoints_company_scoped"])
        self.assertIn("watchlist", body["read_endpoints_company_scoped"])
        self.assertIn("approval_requests", body["read_endpoints_company_scoped"])
        self.assertIn("diff_summary", body["read_endpoints_company_scoped"])
        self.assertEqual(len(body["read_endpoints_company_scoped"]), 16)

    def test_single_company_gaps_do_not_claim_endpoints_are_unscoped(self):
        # With only one company, `gaps` should be empty — and even when a
        # second company exists (asserted in the sibling test below via the
        # narrative/gaps text), nothing should say "no endpoint accepts a
        # company_id filter" or "no company_id filter" anymore.
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        for gap in body["gaps"]:
            self.assertNotIn("no endpoint accepts a company_id filter", gap)
        self.assertNotIn("no endpoint accepts a company_id filter", body["narrative"])
        self.assertNotIn("no company_id filter", body["narrative"])

    def test_second_company_gaps_do_not_claim_missing_scoping(self):
        self.env["res.company"].create({"name": "AH-0177 Readiness Second Co"})
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["multi_company_active"])
        joined_gaps = " ".join(body["gaps"])
        self.assertNotIn("aggregate records across ALL companies", joined_gaps)

    def test_narrative_names_switch_company_as_the_session_switching_answer(self):
        # AH-0179: multi_company_readiness used to call session-level company
        # switching the "remaining gap" in its narrative. Now that
        # /agentic/v1/switch_company exists, the narrative should point at
        # it instead of describing switching as unsolved.
        self.env["res.company"].create({"name": "AH-0179 Readiness Second Co"})
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn("switch_company", body["narrative"])
        self.assertTrue(body["switch_company"]["available"])
        self.assertEqual(body["switch_company"]["endpoint"], "/agentic/v1/switch_company")

    def test_unconfigured_allowlist_reports_not_configured_and_names_gap(self):
        # AH-0178: before AGENTIC_HEADLESS_COMPANY_ALLOWLIST exists for any
        # key, multi_company_readiness should say so explicitly (once a
        # second company makes the gap relevant) rather than silently
        # omitting the new company_allowlist block.
        self.env["res.company"].create({"name": "AH-0178 Readiness Second Co"})
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(body["company_allowlist"]["configured"])
        self.assertIsNone(body["company_allowlist"]["caller_allowed_companies"])
        joined_gaps = " ".join(body["gaps"])
        self.assertIn("company allowlist", joined_gaps)

    def test_configured_allowlist_reports_caller_allowed_companies(self):
        other = self.env["res.company"].create({"name": "AH-0178 Readiness Second Co"})
        os.environ["AGENTIC_HEADLESS_COMPANY_ALLOWLIST"] = f"correct-key:{other.id}"
        self._authed_request(body={})
        response = self.controller.multi_company_readiness()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_allowlist"]["configured"])
        self.assertEqual(body["company_allowlist"]["caller_allowed_companies"], [other.id])
        joined_gaps = " ".join(body["gaps"])
        self.assertNotIn("No API key currently has a company allowlist", joined_gaps)

    def test_configured_allowlist_denies_disallowed_company_on_other_endpoints(self):
        # Prove the allowlist is actually enforced end-to-end through
        # resolve_company_scope on a real comprehension route, not just
        # reported by the diagnostic. business_snapshot is the oldest/most
        # basic consumer of resolve_company_scope.
        home = self.env.company
        other = self.env["res.company"].create({"name": "AH-0178 Denied Co"})
        os.environ["AGENTIC_HEADLESS_COMPANY_ALLOWLIST"] = f"correct-key:{home.id}"
        self._authed_request(body={"company_id": other.id})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "company_not_allowed")


@tagged("agentic_headless", "post_install", "-at_install")
class TestSwitchCompanyDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/switch_company` (AH-0179): mints a short-lived
    company_cursor and proves it is actually usable, end-to-end at the
    bound-route level, on a real company-scoped endpoint
    (business_snapshot) instead of only unit-testing the helper functions.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"company_id": self.env.company.id})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_company_id_and_all_companies_returns_400(self):
        self._authed_request(body={})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_company_id")

    def test_unknown_company_id_returns_404(self):
        self._authed_request(body={"company_id": 999999})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_company")

    def test_valid_company_id_mints_cursor(self):
        self._authed_request(body={"company_id": self.env.company.id})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["cursor"])
        self.assertEqual(body["company_id"], self.env.company.id)
        self.assertFalse(body["all_companies"])
        self.assertEqual(body["ttl_seconds"], 900)

    def test_all_companies_mints_cursor_with_no_company_id(self):
        self._authed_request(body={"all_companies": True})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["all_companies"])
        self.assertIsNone(body["company_id"])

    def test_minted_cursor_scopes_business_snapshot_to_target_company(self):
        other = self.env["res.company"].create({"name": "AH-0179 Switch Target Co"})
        self._authed_request(body={"company_id": other.id})
        mint_response = self._body(self.controller.switch_company())
        cursor = mint_response["cursor"]

        self._authed_request(body={"company_cursor": cursor})
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["company_scope"]["company_id"], other.id)

    def test_cursor_rejected_when_replayed_with_different_bearer_token(self):
        self._authed_request(body={"company_id": self.env.company.id})
        mint_response = self._body(self.controller.switch_company())
        cursor = mint_response["cursor"]

        self._set_request(body={"company_cursor": cursor}, headers={"Authorization": "Bearer other-key"})
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "other-key"
        response = self.controller.business_snapshot()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_company_cursor")

    def test_disallowed_company_id_rejected_by_allowlist(self):
        other = self.env["res.company"].create({"name": "AH-0179 Disallowed Co"})
        os.environ["AGENTIC_HEADLESS_COMPANY_ALLOWLIST"] = f"correct-key:{self.env.company.id}"
        self._authed_request(body={"company_id": other.id})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "company_not_allowed")

    def test_disallowed_all_companies_rejected_by_allowlist(self):
        os.environ["AGENTIC_HEADLESS_COMPANY_ALLOWLIST"] = f"correct-key:{self.env.company.id}"
        self._authed_request(body={"all_companies": True})
        response = self.controller.switch_company()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "company_not_allowed")


@tagged("agentic_headless", "post_install", "-at_install")
class TestApprovalRequestsDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/approval_requests` (AH-0175): had no dispatch-level
    coverage at all despite being the gateway every approval-gated write
    route (module_install, prune_audit_logs, execute_plan's durable
    references) funnels through. Also exercises the fix this item makes:
    `action=list` previously never passed `include_plan=True` to
    `serialize_approval_request`, so an agent holding an `AHR-...` reference
    (e.g. from `plan_and_submit`/`module_install`) had no way to read back
    what plan/normalized_operations it actually points at via the API --
    only `action=create`'s immediate response included that detail, and
    only the Odoo UI could show it afterward. Now a single-reference lookup
    (`approval_reference` filter) or an explicit `include_plan: true` also
    returns it.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _create_approval(self):
        self._authed_request(body={
            "action": "create",
            "goal": "AH-0175 dispatch test goal",
            "operations": [{"operation": "search_read", "payload": {"model": "res.partner"}}],
        })
        body = self._body(self.controller.approval_requests())
        return body["approval_request"]["approval_reference"]

    def test_missing_auth_returns_401(self):
        self._set_request(body={"action": "list"})
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_create_response_includes_plan_detail(self):
        self._authed_request(body={
            "action": "create",
            "goal": "AH-0175 create detail check",
            "operations": [{"operation": "search_read", "payload": {"model": "res.partner"}}],
        })
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(body["ok"])
        item = body["approval_request"]
        self.assertIn("plan", item)
        self.assertIn("normalized_operations", item)
        self.assertTrue(item["approval_reference"].startswith("AHR-"))

    def test_list_without_filter_omits_plan_detail_by_default(self):
        self._create_approval()
        self._authed_request(body={"action": "list"})
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertGreaterEqual(body["count"], 1)
        for item in body["approval_requests"]:
            self.assertNotIn("plan", item)
            self.assertNotIn("normalized_operations", item)

    def test_list_filtered_by_reference_includes_plan_detail(self):
        reference = self._create_approval()
        self._authed_request(body={"action": "list", "approval_reference": reference})
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["count"], 1)
        item = body["approval_requests"][0]
        self.assertEqual(item["approval_reference"], reference)
        self.assertIn("plan", item)
        self.assertIn("normalized_operations", item)
        self.assertEqual(item["plan"]["operations"][0]["operation"], "search_read")

    def test_list_with_explicit_include_plan_flag(self):
        self._create_approval()
        self._authed_request(body={"action": "list", "include_plan": True})
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(body["count"], 1)
        for item in body["approval_requests"]:
            self.assertIn("plan", item)
            self.assertIn("normalized_operations", item)

    def test_list_invalid_sort_returns_400(self):
        self._authed_request(body={"action": "list", "sort": "newest-first"})
        response = self.controller.approval_requests()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_sort")

    def _create_approval_with_risk(self, risk, goal):
        self._authed_request(body={
            "action": "create",
            "goal": goal,
            "risk": risk,
            "operations": [{"operation": "search_read", "payload": {"model": "res.partner"}}],
        })
        body = self._body(self.controller.approval_requests())
        return body["approval_request"]["approval_reference"]

    def test_list_sort_oldest_orders_by_create_date_ascending(self):
        older_ref = self._create_approval()
        newer_ref = self._create_approval()
        self._authed_request(body={"action": "list", "sort": "oldest", "limit": 100})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertLess(refs.index(older_ref), refs.index(newer_ref))

    def test_list_sort_risk_orders_high_before_low_regardless_of_age(self):
        low_ref = self._create_approval_with_risk("low", "AH-0176 low risk, created first")
        high_ref = self._create_approval_with_risk("high", "AH-0176 high risk, created second")
        self._authed_request(body={"action": "list", "sort": "risk", "limit": 100})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertLess(refs.index(high_ref), refs.index(low_ref))

    def test_list_goal_contains_filters_case_insensitively(self):
        # AH-0207: approval_requests action=list had exact `approval_reference`
        # lookup but no free-text filter, unlike audit_query's NL search over
        # the audit trail -- an operator or agent scanning the approval queue
        # for "that manufacturing plan" had to page through every pending
        # request by eye. `goal_contains` does a case-insensitive substring
        # match against `goal`, mirroring the existing `ilike` idiom used
        # elsewhere in the controller (e.g. nl_search's partner-name match).
        manufacture_ref = self._create_approval_with_risk("low", "Manufacture a batch of Hardware Gateway Nodes")
        purchase_ref = self._create_approval_with_risk("low", "Create a purchase order for vendor Acme")

        self._authed_request(body={"action": "list", "goal_contains": "manufacture", "limit": 100})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertIn(manufacture_ref, refs)
        self.assertNotIn(purchase_ref, refs)

        self._authed_request(body={"action": "list", "goal_contains": "MANUFACTURE", "limit": 100})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertIn(manufacture_ref, refs, "goal_contains must be case-insensitive")

    def test_list_goal_contains_no_match_returns_empty(self):
        self._create_approval_with_risk("low", "AH-0207 goal_contains no-match control")
        self._authed_request(body={"action": "list", "goal_contains": "nonexistent-goal-text-xyz", "limit": 100})
        body = self._body(self.controller.approval_requests())
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["approval_requests"], [])

    def test_list_excludes_request_targeting_foreign_company_write_unless_scoped(self):
        # AH-0195: agentic.approval.request carries no company_id of its own, so the
        # approval queue used to list every pending plan regardless of which company's
        # records its write operations touched — the same "arbitrary id, no scope list
        # entry" pattern AH-0194 closed for watchlist. A plan writing to a foreign-company
        # record must not surface in the default-scoped list, only with an explicit
        # company_id override.
        other_company = self.env["res.company"].create({"name": "AH-0195 Approval Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH-0195 Foreign Approval Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={
            "action": "create",
            "goal": "AH-0195 foreign write plan",
            "operations": [{
                "operation": "write",
                "payload": {"model": "res.partner", "ids": [partner.id], "values": {"ref": "AH-0195"}},
            }],
        })
        create_body = self._body(self.controller.approval_requests())
        approval_reference = create_body["approval_request"]["approval_reference"]

        self._authed_request(body={"action": "list", "limit": 100})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertNotIn(approval_reference, refs, "foreign-company write plan must not appear in default-scoped list")
        self.assertTrue(body["company_scoped"])

        self._authed_request(body={"action": "list", "limit": 100, "company_id": other_company.id})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertIn(approval_reference, refs)

    def test_list_all_companies_overrides_default_scope_for_approval_requests(self):
        other_company = self.env["res.company"].create({"name": "AH-0195 Approval All Companies Co"})
        partner = self.env["res.partner"].create({
            "name": "AH-0195 All Companies Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={
            "action": "create",
            "goal": "AH-0195 all_companies override plan",
            "operations": [{
                "operation": "write",
                "payload": {"model": "res.partner", "ids": [partner.id], "values": {"ref": "AH-0195"}},
            }],
        })
        create_body = self._body(self.controller.approval_requests())
        approval_reference = create_body["approval_request"]["approval_reference"]

        self._authed_request(body={"action": "list", "limit": 100, "all_companies": True})
        body = self._body(self.controller.approval_requests())
        refs = [item["approval_reference"] for item in body["approval_requests"]]
        self.assertIn(approval_reference, refs)
        self.assertFalse(body["company_scoped"])

    def test_create_stores_resolved_company_id_from_write_operation(self):
        # Companion to AH-0195's inference-based scope filter: `company_id` is now
        # resolved and stored on the record at creation time (fast path), instead of
        # only ever being inferred on each `list` call. A write op touching a single
        # foreign company's record should populate it immediately.
        other_company = self.env["res.company"].create({"name": "AH-0226 Company Field Co"})
        partner = self.env["res.partner"].create({
            "name": "AH-0226 Company Field Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={
            "action": "create",
            "goal": "AH-0226 stored company_id plan",
            "operations": [{
                "operation": "write",
                "payload": {"model": "res.partner", "ids": [partner.id], "values": {"ref": "AH-0226"}},
            }],
        })
        create_body = self._body(self.controller.approval_requests())
        self.assertEqual(create_body["approval_request"]["company_id"], other_company.id)

        approval = self.env["agentic.approval.request"].search(
            [("approval_reference", "=", create_body["approval_request"]["approval_reference"])]
        )
        self.assertEqual(approval.company_id.id, other_company.id)

    def test_create_leaves_company_id_empty_for_search_read_only_plan(self):
        # A read-only plan (no write operation) has no identifiable target record, so
        # inference must not invent a company_id -- mirrors `checkable = False` passing
        # through unscoped in `_approval_request_in_company_scope`.
        reference = self._create_approval()
        approval = self.env["agentic.approval.request"].search(
            [("approval_reference", "=", reference)]
        )
        self.assertFalse(approval.company_id)

    def test_create_leaves_company_id_empty_when_write_targets_span_two_companies(self):
        # Ambiguous input (ids resolving to more than one distinct company) must not
        # collapse to an arbitrary single company_id.
        company_a = self.env["res.company"].create({"name": "AH-0226 Ambiguous Co A"})
        company_b = self.env["res.company"].create({"name": "AH-0226 Ambiguous Co B"})
        partner_a = self.env["res.partner"].create({"name": "AH-0226 Ambiguous Partner A", "company_id": company_a.id})
        partner_b = self.env["res.partner"].create({"name": "AH-0226 Ambiguous Partner B", "company_id": company_b.id})

        self._authed_request(body={
            "action": "create",
            "goal": "AH-0226 ambiguous company plan",
            "operations": [{
                "operation": "write",
                "payload": {
                    "model": "res.partner",
                    "ids": [partner_a.id, partner_b.id],
                    "values": {"ref": "AH-0226"},
                },
            }],
        })
        create_body = self._body(self.controller.approval_requests())
        self.assertIsNone(create_body["approval_request"]["company_id"])


class TestWatchlistDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/watchlist` (AH-0126) had zero dispatch-level coverage —

    unlike every endpoint touched by the AH-0157-AH-0183 dispatch-coverage
    sweep, `watchlist` was never on the `COMPANY_SCOPED_READ_ENDPOINTS` list
    (it watches an arbitrary caller-chosen model+id, not a fixed ERP domain),
    so it was skipped by that sweep entirely. It is a stateful,
    model-backed endpoint (`agentic.watchlist`) reachable from the MCP
    server's 21st tool (`odoo_watchlist`) and used by agent loops to avoid
    polling `entity_summary` repeatedly, so its four actions
    (subscribe/unsubscribe/list/check) are worth the same auth-guard +
    happy-path + edge-case treatment every other route has.

    AH-0194 closed the actual gap that comment named: `subscribe` had no
    company guard at all (an agent could watch any foreign-company record by
    id), and `check` returned that record's full current data in `hits` on
    every poll. `watchlist` now calls `resolve_company_scope()` in both
    branches and is on `COMPANY_SCOPED_READ_ENDPOINTS` — see the two
    `test_subscribe_foreign_company_...`/`test_check_excludes_foreign_company_...`
    cases below.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"action": "list"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_action_returns_400(self):
        self._authed_request(body={})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_action")

    def test_invalid_action_returns_400(self):
        self._authed_request(body={"action": "spy"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_action")

    def test_subscribe_missing_model_returns_400(self):
        self._authed_request(body={"action": "subscribe", "id": 1})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "model_required")

    def test_subscribe_missing_id_returns_400(self):
        self._authed_request(body={"action": "subscribe", "model": "res.partner"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "id_required")

    def test_subscribe_resolves_entity_alias_and_returns_watch_id(self):
        partner = self.env["res.partner"].create({"name": "AH-0184 Watchlist Customer"})
        self._authed_request(body={
            "action": "subscribe",
            "model": "customer",  # alias -> res.partner
            "id": partner.id,
            "label": "Watch my customer",
        })
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["watched_model"], "res.partner")
        self.assertEqual(body["watched_id"], partner.id)
        self.assertEqual(body["label"], "Watch my customer")
        self.assertIsInstance(body["watch_id"], int)

    def test_unsubscribe_missing_watch_id_returns_400(self):
        self._authed_request(body={"action": "unsubscribe"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "watch_id_required")

    def test_unsubscribe_unknown_watch_id_returns_404(self):
        self._authed_request(body={"action": "unsubscribe", "watch_id": 999999})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_unsubscribe_marks_watch_expired_and_hides_it_from_list(self):
        partner = self.env["res.partner"].create({"name": "AH-0184 Unsubscribe Customer"})
        self._authed_request(body={"action": "subscribe", "model": "res.partner", "id": partner.id})
        watch_id = self._body(self.controller.watchlist())["watch_id"]

        self._authed_request(body={"action": "unsubscribe", "watch_id": watch_id})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["watch_id"], watch_id)

        self._authed_request(body={"action": "list"})
        body = self._body(self.controller.watchlist())
        self.assertNotIn(watch_id, [w["watch_id"] for w in body["watches"]])

    def test_list_returns_only_active_watches(self):
        partner = self.env["res.partner"].create({"name": "AH-0184 List Customer"})
        self._authed_request(body={"action": "subscribe", "model": "res.partner", "id": partner.id})
        watch_id = self._body(self.controller.watchlist())["watch_id"]

        self._authed_request(body={"action": "list"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        ids = [w["watch_id"] for w in body["watches"]]
        self.assertIn(watch_id, ids)

    def test_list_label_contains_filters_case_insensitively(self):
        # AH-0208: watchlist's `list` action had no free-text filter, the
        # same exact-match-only limitation `approval_requests` had before
        # AH-0207 added `goal_contains`. `label_contains` mirrors that
        # `ilike` idiom against the watch's `name` (label) field.
        partner = self.env["res.partner"].create({"name": "AH-0208 Label Filter Customer"})
        self._authed_request(body={
            "action": "subscribe",
            "model": "res.partner",
            "id": partner.id,
            "label": "Manufacturing escalation watch",
        })
        manufacture_id = self._body(self.controller.watchlist())["watch_id"]

        self._authed_request(body={
            "action": "subscribe",
            "model": "res.partner",
            "id": partner.id,
            "label": "Purchase order watch",
        })
        purchase_id = self._body(self.controller.watchlist())["watch_id"]

        self._authed_request(body={"action": "list", "label_contains": "manufactur"})
        body = self._body(self.controller.watchlist())
        ids = [w["watch_id"] for w in body["watches"]]
        self.assertIn(manufacture_id, ids)
        self.assertNotIn(purchase_id, ids)

        self._authed_request(body={"action": "list", "label_contains": "MANUFACTUR"})
        body = self._body(self.controller.watchlist())
        ids = [w["watch_id"] for w in body["watches"]]
        self.assertIn(manufacture_id, ids, "label_contains must be case-insensitive")

    def test_list_label_contains_no_match_returns_empty(self):
        partner = self.env["res.partner"].create({"name": "AH-0208 No Match Customer"})
        self._authed_request(body={
            "action": "subscribe",
            "model": "res.partner",
            "id": partner.id,
            "label": "AH-0208 label_contains no-match control",
        })
        self._body(self.controller.watchlist())

        self._authed_request(body={"action": "list", "label_contains": "nonexistent-label-text-xyz"})
        body = self._body(self.controller.watchlist())
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["watches"], [])

    def test_check_reports_unchanged_when_record_untouched_since_subscribe(self):
        partner = self.env["res.partner"].create({"name": "AH-0184 Check Customer"})
        self._authed_request(body={"action": "subscribe", "model": "res.partner", "id": partner.id})
        self._body(self.controller.watchlist())

        self._authed_request(body={"action": "check"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["hit_count"], 0)
        self.assertEqual(body["unchanged_count"], 1)
        self.assertEqual(body["error_count"], 0)

    def test_check_reports_hit_when_watched_record_written_after_subscribe(self):
        partner = self.env["res.partner"].create({"name": "AH-0184 Hit Customer"})
        self._authed_request(body={"action": "subscribe", "model": "res.partner", "id": partner.id})
        watch_id = self._body(self.controller.watchlist())["watch_id"]

        # Force last_checked_at into the past so the record's write_date
        # (set by this very create, then bumped by the write below) counts
        # as "newer than cutoff" without relying on a real sleep.
        self.env["agentic.watchlist"].sudo().browse(watch_id).write({
            "last_checked_at": odoo_fields.Datetime.now() - timedelta(minutes=5),
        })
        partner.write({"name": "AH-0184 Hit Customer (renamed)"})

        self._authed_request(body={"action": "check"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["hit_count"], 1)
        self.assertEqual(body["hits"][0]["watch_id"], watch_id)
        self.assertEqual(body["hits"][0]["record"]["display_name"], "AH-0184 Hit Customer (renamed)")

    def test_check_reports_error_for_watch_on_nonexistent_model(self):
        self.env["agentic.watchlist"].sudo().create({
            "name": "Watch bogus model",
            "watched_model": "not.a.real.model",
            "watched_id": 1,
            "state": "active",
        })

        self._authed_request(body={"action": "check"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["hit_count"], 0)
        self.assertEqual(body["error_count"], 1)
        self.assertEqual(body["errors"][0]["error"], "model 'not.a.real.model' not available")

    def test_subscribe_foreign_company_record_reports_not_found_and_succeeds_with_company_id(self):
        # AH-0194: watchlist was never on COMPANY_SCOPED_READ_ENDPOINTS — an
        # agent could subscribe to (and later read full detail on, via
        # check's "hits") a record belonging to another company. Mirrors the
        # entity_summary/batch_entity_summary precedent: not_found unless the
        # caller explicitly passes the record's own company_id.
        other_company = self.env["res.company"].create({"name": "AH-0194 Watchlist Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH-0194 Foreign Watchlist Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={"action": "subscribe", "model": "res.partner", "id": partner.id})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 404, "foreign-company record must not be watchable by default")
        self.assertEqual(body["error"]["code"], "not_found")

        self._authed_request(body={
            "action": "subscribe",
            "model": "res.partner",
            "id": partner.id,
            "company_id": other_company.id,
        })
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["watched_id"], partner.id)

    def test_check_excludes_foreign_company_hit_unless_scoped_with_all_companies(self):
        # Same AH-0194 gap, but for `check`: a watch created with an explicit
        # company_id override (so subscribe succeeded) must still not leak
        # the record's current data through a default-scoped `check` call —
        # only `all_companies: true` (or the matching company_id) may see it.
        other_company = self.env["res.company"].create({"name": "AH-0194 Watchlist Check Foreign Co"})
        partner = self.env["res.partner"].create({
            "name": "AH-0194 Foreign Check Customer",
            "company_id": other_company.id,
        })

        self._authed_request(body={
            "action": "subscribe",
            "model": "res.partner",
            "id": partner.id,
            "company_id": other_company.id,
        })
        watch_id = self._body(self.controller.watchlist())["watch_id"]
        self.env["agentic.watchlist"].sudo().browse(watch_id).write({
            "last_checked_at": odoo_fields.Datetime.now() - timedelta(minutes=5),
        })
        partner.write({"name": "AH-0194 Foreign Check Customer (renamed)"})

        self._authed_request(body={"action": "check"})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["hit_count"], 0)
        self.assertEqual(body["error_count"], 1)
        self.assertEqual(body["errors"][0]["watch_id"], watch_id)

        self._authed_request(body={"action": "check", "all_companies": True})
        response = self.controller.watchlist()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["hit_count"], 1)
        self.assertEqual(body["hits"][0]["watch_id"], watch_id)
        self.assertEqual(body["hits"][0]["record"]["display_name"], "AH-0194 Foreign Check Customer (renamed)")


@tagged("agentic_headless", "post_install", "-at_install")
class TestDiffSummaryDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/diff_summary` (AH-0012's sibling, reads `business_snapshot`
    history off `agentic.request.log`) had zero dispatch-level coverage — one
    of the five endpoints AH-0184's daily note named (`diff_summary`,
    `saas_onboarding`, `action_plan`, `plan_and_submit`, `call`) as still
    untested at that level. Unlike `watchlist`, it has no dedicated model of
    its own: it reads prior successful `business_snapshot` responses back out
    of `agentic.request.log.response_json`, so these tests seed that log
    table directly with fixture business_snapshot payloads rather than going
    through the real `business_snapshot()` handler.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        # list_successful_business_snapshot_logs() reads real history off
        # agentic.request.log with no per-test isolation of its own (there is
        # no caller-supplied marker to filter on, unlike audit_logs/
        # audit_query's endpoint filter), and this dev database carries real
        # business_snapshot logs from the daily loop's own HTTP smoke tests.
        # Clear them here so each test's snapshot history is exactly the
        # fixtures it seeds, same as every other test in this class expects.
        self.env["agentic.request.log"].sudo().search([
            ("endpoint", "=", "/agentic/v1/business_snapshot"),
        ]).unlink()

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _seed_snapshot_log(self, erp_surface, module_names, company_id=None):
        response_payload = {
            "erp_surface": erp_surface,
            "installed_modules": {"names": module_names},
        }
        if company_id is not None:
            response_payload["company_scope"] = {"scoped": True, "company_id": company_id}
        return self.env["agentic.request.log"].sudo().create({
            "name": "Agentic API request",
            "endpoint": "/agentic/v1/business_snapshot",
            "method": "POST",
            "status_code": 200,
            "ok": True,
            "authenticated": True,
            "response_json": json.dumps(response_payload),
        })

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_no_snapshot_history_returns_404(self):
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "no_snapshot_history")

    def test_only_one_snapshot_returns_409(self):
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            ["crm"],
        )
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body["error"]["code"], "insufficient_snapshot_history")

    def test_default_diffs_two_most_recent_snapshots(self):
        from_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            ["crm"],
        )
        to_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 5, "available": True}],
            ["crm", "sale_management"],
        )
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["compared"]["from"]["request_log_id"], from_log.id)
        self.assertEqual(body["compared"]["to"]["request_log_id"], to_log.id)
        self.assertEqual(body["net_count_delta"], 2)
        self.assertEqual(body["changed_domain_count"], 1)
        self.assertEqual(body["domain_changes"][0]["delta"], 2)
        self.assertEqual(body["module_changes"]["added"], ["sale_management"])
        self.assertEqual(body["module_changes"]["removed"], [])

    def test_unknown_to_id_returns_404(self):
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])
        self._authed_request(body={"to_id": 999999})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "to_id_not_found")

    def test_unknown_from_id_returns_404(self):
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])
        self._authed_request(body={"from_id": 999999})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "from_id_not_found")

    def test_identical_from_and_to_id_returns_400(self):
        log = self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])
        self._authed_request(body={"from_id": log.id, "to_id": log.id})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "identical_snapshots")

    def test_mismatched_company_scope_flagged_in_response(self):
        from_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            ["crm"],
            company_id=1,
        )
        to_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 5, "available": True}],
            ["crm"],
            company_id=2,
        )
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["company_scope_mismatch"])
        self.assertEqual(body["compared"]["from"]["company_id"], 1)
        self.assertEqual(body["compared"]["to"]["company_id"], 2)
        self.assertEqual(body["compared"]["from"]["request_log_id"], from_log.id)
        self.assertEqual(body["compared"]["to"]["request_log_id"], to_log.id)
        self.assertTrue(any("mix two different companies" in caveat for caveat in body["caveats"]))

    def test_matching_company_scope_not_flagged(self):
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            ["crm"],
            company_id=1,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 5, "available": True}],
            ["crm"],
            company_id=1,
        )
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(body["company_scope_mismatch"])
        self.assertFalse(any("mix two different companies" in caveat for caveat in body["caveats"]))

    def test_default_request_reports_company_filter_not_applied(self):
        # AH-0209: `company_filter` is new -- confirm the default (no
        # company_id passed) call reports it was not applied, matching the
        # pinned default behavior of comparing the two most recent snapshots
        # regardless of company.
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])
        self._authed_request(body={})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["company_filter"], {"applied": False, "company_id": None})

    def test_company_id_filter_excludes_foreign_company_snapshot(self):
        # AH-0209: an explicit company_id restricts the snapshot history
        # diff_summary picks from/to out of, so a foreign-company snapshot
        # taken in between two same-company snapshots can't quietly become
        # one side of the comparison.
        own_company_id = self.env.company.id
        other_company = self.env["res.company"].create({"name": "AH-0209 DiffSummary Foreign Co"})

        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}],
            [],
            company_id=own_company_id,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 99, "available": True}],
            [],
            company_id=other_company.id,
        )
        to_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            [],
            company_id=own_company_id,
        )

        self._authed_request(body={"company_id": own_company_id})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["company_filter"], {"applied": True, "company_id": own_company_id})
        self.assertEqual(body["compared"]["to"]["request_log_id"], to_log.id)
        self.assertEqual(body["compared"]["to"]["company_id"], own_company_id)
        self.assertEqual(body["compared"]["from"]["company_id"], own_company_id)
        self.assertFalse(body["company_scope_mismatch"])
        self.assertEqual(body["net_count_delta"], 2)

    def test_company_id_filter_leaving_one_snapshot_returns_409(self):
        # Filtering out the only foreign-company snapshot can legitimately
        # collapse history down to a single matching snapshot -- same
        # insufficient_snapshot_history error the unfiltered case uses.
        own_company_id = self.env.company.id
        other_company = self.env["res.company"].create({"name": "AH-0209 DiffSummary Foreign Co 2"})
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}],
            [],
            company_id=own_company_id,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}],
            [],
            company_id=other_company.id,
        )
        self._authed_request(body={"company_id": own_company_id})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body["error"]["code"], "insufficient_snapshot_history")

    def test_company_id_filter_with_no_matching_snapshot_returns_404(self):
        other_company = self.env["res.company"].create({"name": "AH-0209 DiffSummary Foreign Co 3"})
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}],
            [],
            company_id=self.env.company.id,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}],
            [],
            company_id=self.env.company.id,
        )
        self._authed_request(body={"company_id": other_company.id})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "no_snapshot_history_for_company")

    def test_unknown_company_id_returns_404(self):
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])
        self._authed_request(body={"company_id": 999999})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_company")

    def test_company_cursor_filter_excludes_foreign_company_snapshot(self):
        # AH-0213: company_cursor used to be silently ignored by diff_summary
        # (only company_id triggered the opt-in scope check), unlike every
        # other endpoint in COMPANY_SCOPED_READ_ENDPOINTS. Mint a cursor for
        # the caller's own company via switch_company and confirm it now
        # restricts snapshot history the same way an explicit company_id does.
        own_company_id = self.env.company.id
        other_company = self.env["res.company"].create({"name": "AH-0213 DiffSummary Cursor Foreign Co"})

        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}],
            [],
            company_id=own_company_id,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 99, "available": True}],
            [],
            company_id=other_company.id,
        )
        to_log = self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 3, "available": True}],
            [],
            company_id=own_company_id,
        )

        self._authed_request(body={"company_id": own_company_id})
        mint_response = self._body(self.controller.switch_company())
        cursor = mint_response["cursor"]

        self._authed_request(body={"company_cursor": cursor})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["company_filter"], {"applied": True, "company_id": own_company_id})
        self.assertEqual(body["compared"]["to"]["request_log_id"], to_log.id)
        self.assertEqual(body["compared"]["to"]["company_id"], own_company_id)
        self.assertEqual(body["compared"]["from"]["company_id"], own_company_id)
        self.assertFalse(body["company_scope_mismatch"])

    def test_all_companies_cursor_does_not_filter(self):
        # A cursor minted with all_companies: true resolves to company_id
        # None -- the same "no restriction" outcome as the unscoped default,
        # not a filter matching only company_id=None snapshots.
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}],
            [],
            company_id=1,
        )
        self._seed_snapshot_log(
            [{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}],
            [],
            company_id=2,
        )

        self._authed_request(body={"all_companies": True})
        mint_response = self._body(self.controller.switch_company())
        cursor = mint_response["cursor"]

        self._authed_request(body={"company_cursor": cursor})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["company_filter"], {"applied": False, "company_id": None})

    def test_company_cursor_and_company_id_together_is_ambiguous(self):
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 1, "available": True}], [])
        self._seed_snapshot_log([{"domain": "CRM", "model": "crm.lead", "count": 2, "available": True}], [])

        self._authed_request(body={"company_id": self.env.company.id})
        mint_response = self._body(self.controller.switch_company())
        cursor = mint_response["cursor"]

        self._authed_request(body={"company_cursor": cursor, "company_id": self.env.company.id})
        response = self.controller.diff_summary()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "ambiguous_company_scope")


@tagged("agentic_headless", "post_install", "-at_install")
class TestActionPlanDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/action_plan` (AH-0186), the second of the five endpoints
    AH-0184/AH-0185's follow-up named as still untested at the dispatch
    level (`diff_summary` closed by AH-0185; `saas_onboarding`,
    `plan_and_submit`, `call` remain open). `action_plan` is pure and
    read-only -- it never creates/writes/calls anything -- so these tests
    drive the real bound route directly with no fixture seeding beyond the
    `goal` string, picking a template via `select_action_plan_template()`'s
    keyword scoring. The `manufacture`/`mrp` goal deliberately exercises the
    `unavailable_models`/`module_gap_check`/`status: blocked` branch, since
    `mrp.production` is confirmed uninstalled in this dev database (AH-0130/
    AH-0131/AH-0134/AH-0164 all rely on `mrp` staying absent for their own
    HTTP coverage).
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"goal": "create a crm lead for Acme"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_goal_returns_400(self):
        self._authed_request(body={})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_goal")

    def test_matching_goal_returns_draft_plan(self):
        self._authed_request(body={"goal": "create a new crm opportunity for Acme Corp"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["executes"])
        plan = body["plan"]
        self.assertEqual(plan["intent"], "create_crm_lead")
        self.assertEqual(plan["status"], "draft")
        self.assertEqual(plan["unavailable_models"], [])
        self.assertIsNone(plan["module_gap_check"])
        self.assertTrue(plan["operations"])

    def test_unmatched_goal_falls_back_to_generic_template(self):
        self._authed_request(body={"goal": "zzz nonsense goal matching no keyword"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["plan"]["intent"], "generic_review_then_plan")
        self.assertEqual(body["plan"]["status"], "draft")

    def test_goal_requiring_unavailable_model_returns_blocked_status(self):
        self._authed_request(body={"goal": "plan a manufacturing production order for 10 units"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        plan = body["plan"]
        self.assertEqual(plan["intent"], "plan_manufacturing_order")
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("mrp.production", plan["unavailable_models"])
        self.assertIsNotNone(plan["module_gap_check"])

    def test_candidate_values_are_echoed_back_unmodified(self):
        self._authed_request(body={
            "goal": "create a crm lead for Acme",
            "candidate_values": {"<opportunity summary>": "Acme renewal"},
        })
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body["plan"]["candidate_values"],
            {"<opportunity summary>": "Acme renewal"},
        )

    def test_onboarding_goal_matches_hr_template_and_reports_module_gap(self):
        # hr.employee is confirmed uninstalled in this dev database (same
        # anchor AH-0130/AH-0131/AH-0134/AH-0164 rely on for mrp.production/
        # purchase.order), so this both proves the new `onboard_employee`
        # template's keyword match and gives module_gap_check a third live
        # HTTP-covered model.
        self._authed_request(body={"goal": "onboard a new employee as sales rep"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        plan = body["plan"]
        self.assertEqual(plan["intent"], "onboard_employee")
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("hr.employee", plan["unavailable_models"])
        self.assertIsNotNone(plan["module_gap_check"])

    def test_project_task_goal_matches_template_and_reports_module_gap(self):
        # project.task is confirmed uninstalled in this dev database (same
        # anchor as hr.employee/mrp.production/purchase.order), so this both
        # proves the new `create_project_task` template's keyword match and
        # gives module_gap_check a fourth live HTTP-covered model.
        self._authed_request(body={"goal": "create a new project task to design the milestone deliverable"})
        response = self.controller.action_plan()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        plan = body["plan"]
        self.assertEqual(plan["intent"], "create_project_task")
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("project.task", plan["unavailable_models"])
        self.assertIsNotNone(plan["module_gap_check"])


@tagged("agentic_headless", "post_install", "-at_install")
class TestSaasOnboardingDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/saas_onboarding` (AH-0186's follow-up names it as the
    next of the three remaining untested endpoints after `action_plan`;
    `plan_and_submit` and `call` still remain open). Read-only and
    side-effect free like `action_plan` and `diff_summary`, so these drive
    the real bound route directly. `purchase` and `mrp` are confirmed
    uninstalled in this dev database (AH-0130/AH-0131/AH-0134/AH-0164), so
    manufacturing/procurement intents are used as a stable anchor for the
    gap/install_order/depends_on branches regardless of which other demo
    modules happen to be installed.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"intent": "I want to sell products online"})
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_intent_and_goals_returns_400(self):
        self._authed_request(body={})
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_intent")

    def test_unmatched_intent_returns_empty_recommendation(self):
        self._authed_request(body={"intent": "zzz nonsense intent matching no keyword"})
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["unmatched"])
        self.assertEqual(body["recommended_modules"], [])
        self.assertEqual(body["gaps"], [])
        self.assertEqual(body["install_order"], [])

    def test_manufacturing_intent_reports_mrp_gap_with_dependencies(self):
        self._authed_request(body={
            "intent": "we need to manufacture goods using a bill of materials and run production work orders",
        })
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["unmatched"])
        gap_modules = [item["module"] for item in body["gaps"]]
        self.assertIn("mrp", gap_modules)
        mrp_gap = next(item for item in body["gaps"] if item["module"] == "mrp")
        self.assertIn("bill of materials", mrp_gap["matched_keywords"])
        self.assertIn("mrp", body["install_order"])
        # mrp depends on stock+purchase; only deps that are themselves gaps
        # should appear, and mrp must come after its gap dependencies.
        if "purchase" in body["install_order"]:
            self.assertLess(
                body["install_order"].index("purchase"), body["install_order"].index("mrp")
            )
            self.assertIn("purchase", mrp_gap["depends_on"])

    def test_goals_list_is_combined_with_intent_text(self):
        self._authed_request(body={
            "intent": "",
            "goals": ["buy from vendor", "procurement of raw materials"],
        })
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        gap_modules = [item["module"] for item in body["gaps"]]
        self.assertIn("purchase", gap_modules)
        self.assertEqual(body["intent"], "buy from vendor procurement of raw materials")

    def test_already_installed_and_gaps_partition_recommended_modules(self):
        self._authed_request(body={
            "intent": "manufacture products with a bill of materials",
        })
        response = self.controller.saas_onboarding()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        recommended_modules = {item["module"] for item in body["recommended_modules"]}
        already_installed_modules = {item["module"] for item in body["already_installed"]}
        gap_modules = {item["module"] for item in body["gaps"]}
        self.assertEqual(recommended_modules, already_installed_modules | gap_modules)
        self.assertEqual(already_installed_modules & gap_modules, set())


@tagged("agentic_headless", "post_install", "-at_install")
class TestCallDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/call` (AH-0187's follow-up names it, alongside
    `plan_and_submit`, as the last of the five dispatch-coverage endpoints
    still untested after `diff_summary`/`action_plan`/`saas_onboarding`).

    Unlike those three, `call` is not read-only -- it invokes arbitrary
    public model methods -- so these tests rely on TransactionCase's
    per-test rollback rather than side-effect-free assertions. They also
    cover the AH-0153/AH-0155 id-list binding convention: when the first
    positional arg is a non-empty list of ints, `call` treats it as the
    record ids to `.browse()` and bind as `self` before invoking, dropping
    it from the positional args forwarded to the method; otherwise the
    method is invoked on an unbound (empty) recordset exactly as the
    caller's args specify.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self.partner = self.env["res.partner"].create({"name": "AH-call Target"})

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner", "method": "read"})
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_method_returns_400(self):
        self._authed_request(body={"model": "res.partner"})
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_method")

    def test_private_method_is_blocked(self):
        self._authed_request(body={"model": "res.partner", "method": "_compute_display_name"})
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "private_method")

    def test_non_list_args_returns_400(self):
        self._authed_request(body={"model": "res.partner", "method": "read", "args": "not-a-list"})
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_call")

    def test_non_dict_kwargs_returns_400(self):
        self._authed_request(body={
            "model": "res.partner",
            "method": "read",
            "args": [[self.partner.id]],
            "kwargs": "not-a-dict",
        })
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_call")

    def test_id_list_convention_binds_recordset_and_drops_ids_from_args(self):
        self._authed_request(body={
            "model": "res.partner",
            "method": "read",
            "args": [[self.partner.id], ["name"]],
        })
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["result"]), 1)
        self.assertEqual(body["result"][0]["name"], "AH-call Target")

    def test_non_id_list_args_call_unbound_recordset(self):
        self._authed_request(body={
            "model": "res.partner",
            "method": "search_count",
            "args": [[("id", "=", self.partner.id)]],
        })
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["result"], 1)

    def test_cross_company_call_blocked_without_all_companies_flag(self):
        other_company = self.env["res.company"].create({"name": "AH-call Other Co"})
        self.partner.write({"company_id": other_company.id})
        self._authed_request(body={
            "model": "res.partner",
            "method": "write",
            "args": [[self.partner.id], {"name": "should-not-apply"}],
        })
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "cross_company_write_blocked")
        self.assertEqual(self.partner.name, "AH-call Target")

    def test_cross_company_call_succeeds_with_all_companies_flag(self):
        other_company = self.env["res.company"].create({"name": "AH-call Other Co 2"})
        self.partner.write({"company_id": other_company.id})
        self._authed_request(body={
            "model": "res.partner",
            "method": "write",
            "args": [[self.partner.id], {"name": "renamed-via-call"}],
            "all_companies": True,
        })
        response = self.controller.call()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(self.partner.name, "renamed-via-call")


@tagged("agentic_headless", "post_install", "-at_install")
class TestPlanAndSubmitDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/plan_and_submit` -- AH-0187/AH-0188's follow-up notes name
    this as the last of the five dispatch-coverage endpoints
    (`diff_summary`/`action_plan`/`saas_onboarding`/`call` already closed)
    still untested at the route level.

    Unlike those four, `plan_and_submit` chains `action_plan` selection,
    placeholder resolution, `module_gap_check`, and (on success) a real
    `agentic.approval.request` create -- so it has four distinct outcome
    branches (`blocked`, `needs_input`, `not_approval_eligible`,
    `submitted_for_approval`) worth covering individually, on top of the
    usual auth/validation guards.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"goal": "create a crm opportunity"})
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_goal_returns_400(self):
        self._authed_request(body={})
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_goal")

    def test_blocked_status_when_required_model_unavailable(self):
        # `mrp` stays uninstalled in this seeded DB (AH-0130/AH-0131/AH-0134
        # rely on it) so `plan_manufacturing_order`'s `mrp.production`
        # requirement is always unmet here, exercising the `blocked` branch.
        self._authed_request(body={"goal": "Plan a new manufacturing production order"})
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "blocked")
        self.assertEqual(body["plan"]["unavailable_models"], ["mrp.production"])
        self.assertIsNotNone(body["plan"]["module_gap_check"])
        self.assertIsNotNone(body["suggested_approval_note"])

    def test_needs_input_status_when_placeholders_unresolved(self):
        self._authed_request(body={"goal": "Create a new crm opportunity for a prospect"})
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "needs_input")
        self.assertIn("<customer name>", body["unresolved_placeholders"])
        self.assertIn("<opportunity summary>", body["unresolved_placeholders"])

    def test_not_approval_eligible_for_comprehension_only_plan(self):
        self._authed_request(body={
            "goal": "Summarize what changed recently in the business status snapshot",
        })
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "not_approval_eligible")
        self.assertEqual(body["plan"]["unavailable_models"], [])

    def test_submitted_for_approval_creates_durable_approval_request(self):
        self._authed_request(body={
            "goal": "Create a new crm opportunity for a prospect",
            "candidate_values": {
                "<customer name>": "Acme Corp",
                "<opportunity summary>": "Big expansion deal",
                "<res.partner id, optional>": "",
                "<amount, optional>": "",
                "<0-100, optional>": "",
            },
        })
        response = self.controller.plan_and_submit()
        body = self._body(response)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "submitted_for_approval")
        approval_reference = body["approval_request"]["approval_reference"]
        self.assertTrue(approval_reference.startswith("AHR-"))
        record = self.env["agentic.approval.request"].sudo().search(
            [("approval_reference", "=", approval_reference)]
        )
        self.assertEqual(len(record), 1)
        self.assertEqual(record.risk, "medium")
        self.assertEqual(
            body["execution_contract"]["approval_reference"], approval_reference
        )


@tagged("agentic_headless", "post_install", "-at_install")
class TestPermissionProfilesDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/permission_profiles` (AH-0104) has had `profile_directory()`
    unit-covered only indirectly via `capabilities`' dispatch tests -- the
    route itself, including its `key_bound` vs `header` mode switch, had zero
    dispatch-level coverage. Closes one of the two zero-dispatch-coverage
    discovery endpoints named in the AH-0196 re-skim (alongside
    `risk_classification`): no `enforce_profile()` call, so every known
    profile can read this endpoint regardless of active profile."""

    def test_no_key_configured_returns_503(self):
        response = self.controller.permission_profiles()
        body = self._body(response)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(body["error"]["code"], "api_key_not_configured")

    def test_wrong_token_returns_401(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self._set_request(headers={"Authorization": "Bearer wrong-key"})
        response = self.controller.permission_profiles()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_header_mode_reports_active_profile_from_header(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self._set_request(headers={
            "Authorization": "Bearer correct-key",
            "X-Agentic-Profile": "finance",
        })
        response = self.controller.permission_profiles()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "header")
        self.assertFalse(body["selection"]["key_bound_mode"])
        self.assertEqual(body["active_profile"]["name"], "finance")
        self.assertEqual(body["default_profile"], "admin")
        profile_names = {entry["name"] for entry in body["profiles"]}
        self.assertEqual(profile_names, {"executive", "ops", "finance", "admin"})

    def test_key_bound_mode_reports_profile_locked_to_key(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive"
        self._set_request(headers={
            "Authorization": "Bearer k1",
            "X-Agentic-Profile": "admin",
        })
        response = self.controller.permission_profiles()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["mode"], "key_bound")
        self.assertTrue(body["selection"]["key_bound_mode"])
        self.assertEqual(body["active_profile"]["name"], "executive")

    def test_unknown_profile_header_returns_403(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"
        self._set_request(headers={
            "Authorization": "Bearer correct-key",
            "X-Agentic-Profile": "not-a-real-profile",
        })
        response = self.controller.permission_profiles()
        body = self._body(response)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(body["error"]["code"], "unknown_profile")


@tagged("agentic_headless", "post_install", "-at_install")
class TestRiskClassificationDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/risk_classification` (AH-0105) wraps the already
    unit-tested `classify_operations_risk()` helper (`test_risk_classifier.py`)
    but had never been exercised through the bound route itself -- the three
    input shapes it accepts (`plan.operations`, bare `operations` list, a
    single `operation` object) and its request-shape error branches had zero
    dispatch-level coverage. The other of the two zero-dispatch-coverage
    discovery endpoints named in the AH-0196 re-skim. No `enforce_profile()`
    call either: this only classifies a caller-supplied operations list, it
    never reads or writes a real record, so every profile may call it."""

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"operations": []})
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_operations_returns_400(self):
        self._authed_request(body={})
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "invalid_classification_request")

    def test_too_many_operations_returns_400(self):
        self._authed_request(body={
            "operations": [{"operation": "search_read", "model": "res.partner"}] * 51,
        })
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "too_many_operations")

    def test_single_operation_object_is_wrapped_and_classified(self):
        self._authed_request(body={"operation": "search_read", "model": "res.partner"})
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["executes"])
        self.assertEqual(body["classification"]["operation_count"], 1)
        self.assertEqual(body["classification"]["risk"], "low")
        self.assertFalse(body["classification"]["requires_approval"])

    def test_plan_operations_shape_classifies_destructive_as_high_risk(self):
        self._authed_request(body={
            "plan": {"operations": [{"operation": "unlink", "model": "res.partner", "id": 1}]},
        })
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["classification"]["risk"], "high")
        self.assertTrue(body["classification"]["destructive"])
        self.assertTrue(body["classification"]["requires_approval"])
        self.assertIn("financial_models", body["policy"])
        self.assertIn("/agentic/v1/approval_requests", body["next_step"])

    def test_financial_model_write_classifies_as_high_risk(self):
        self._authed_request(body={
            "operations": [{"operation": "write", "model": "account.move", "id": 1, "values": {"state": "posted"}}],
        })
        response = self.controller.risk_classification()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["classification"]["risk"], "high")
        self.assertTrue(body["classification"]["financial"])


@tagged("agentic_headless", "post_install", "-at_install")
class TestSearchReadDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/search_read` is the oldest endpoint in the addon (AH-0002,
    the very first headless CRUD route) and, per the AH-0196 daily note's
    re-skim, the one route with zero test coverage at any level -- not even
    a helper-level unit test, unlike every other endpoint that had at least
    that before getting dispatch-level coverage.

    It is also not on `COMPANY_SCOPED_READ_ENDPOINTS`: it is the raw,
    generic `model.search_read(domain, fields, offset, limit, order)`
    passthrough and never calls `resolve_company_scope()` or
    `enforce_profile()`, so it is intentionally out of scope for a
    company-guard fix here -- these tests pin its current (profile- and
    company-agnostic) behavior so a future change is a deliberate decision,
    not a silent regression.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def test_missing_auth_returns_401(self):
        self._set_request(body={"model": "res.partner"})
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_model_returns_400(self):
        self._authed_request(body={})
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_model")

    def test_unknown_model_returns_404(self):
        self._authed_request(body={"model": "not.a.real.model"})
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "unknown_model")

    def test_domain_and_fields_return_matching_rows(self):
        self.env["res.partner"].create({
            "name": "AH0197SearchReadCustomer",
            "customer_rank": 1,
        })
        self._authed_request(body={
            "model": "res.partner",
            "domain": [["name", "=", "AH0197SearchReadCustomer"]],
            "fields": ["name", "customer_rank"],
        })
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["rows"][0]["name"], "AH0197SearchReadCustomer")
        self.assertEqual(set(body["rows"][0].keys()), {"id", "name", "customer_rank"})

    def test_default_domain_and_limit_apply_when_omitted(self):
        self._authed_request(body={"model": "res.partner"})
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertLessEqual(body["count"], 80)

    def test_limit_is_bounded_to_max_limit(self):
        self._authed_request(body={"model": "res.partner", "limit": 99999})
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(body["count"], agentic_main.MAX_LIMIT)

    def test_offset_skips_records_by_order(self):
        base_name = "AH0197SearchReadOffset"
        for index in range(3):
            self.env["res.partner"].create({"name": f"{base_name}{index}"})
        domain = [["name", "like", base_name]]
        self._authed_request(body={
            "model": "res.partner",
            "domain": domain,
            "fields": ["name"],
            "order": "name asc",
        })
        full_response = self.controller.search_read()
        full_body = self._body(full_response)

        self._authed_request(body={
            "model": "res.partner",
            "domain": domain,
            "fields": ["name"],
            "order": "name asc",
            "offset": 1,
        })
        offset_response = self.controller.search_read()
        offset_body = self._body(offset_response)

        self.assertEqual(offset_body["count"], full_body["count"] - 1)
        self.assertEqual(offset_body["rows"][0]["name"], full_body["rows"][1]["name"])

    def test_cross_company_record_is_visible_without_company_scoping(self):
        other_company = self.env["res.company"].create({"name": "AH0197OtherCo"})
        self.env["res.partner"].create({
            "name": "AH0197ForeignCompanyPartner",
            "company_id": other_company.id,
        })
        self._authed_request(body={
            "model": "res.partner",
            "domain": [["name", "=", "AH0197ForeignCompanyPartner"]],
        })
        response = self.controller.search_read()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["count"], 1)


@tagged("agentic_headless", "post_install", "-at_install")
class TestOkfBundleDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/okf_bundle` (AH-0012) had helper-level coverage only
    (`test_okf_bundle.py` exercises `build_okf_bundle()` directly), never
    through the bound route -- the gap AH-0197's daily note named as the
    best next target after `search_read`.

    It is `type="http"` (GET or POST, body optional) rather than the usual
    JSON POST routes, and it is intentionally not on
    `COMPANY_SCOPED_READ_ENDPOINTS`: it exports the whole dev company's
    static catalog/schema shape, not a per-id lookup, which AH-0195's
    daily note already identified as a different (and already-documented)
    scope question than the "arbitrary id" leak pattern fixed elsewhere.
    These tests pin that current behavior plus the route-level auth guard
    and the `sample_limit` capping that is otherwise only proven against
    `build_okf_bundle()` in isolation.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    @staticmethod
    def _find_file(body, path):
        return next((f for f in body["files"] if f["path"] == path), None)

    @staticmethod
    def _domain_file_sample(body, path):
        domain_file = TestOkfBundleDispatch._find_file(body, path)
        match = re.search(r"```json\n(.*?)\n```", domain_file["content"], re.DOTALL)
        return json.loads(match.group(1)) if match else []

    def test_missing_auth_returns_401(self):
        self._set_request(body={})
        response = self.controller.okf_bundle()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_default_request_returns_full_bundle_shape(self):
        self._authed_request(body={})
        response = self.controller.okf_bundle()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["okf_version"], "0.1")
        self.assertEqual(body["bundle_name"], "odoo-agentic-headless")
        self.assertTrue(body["generated_at"])
        self.assertEqual(body["file_count"], len(body["files"]))

        expected_count = (
            4
            + len(agentic_main.ERP_MODEL_CATALOG)
            + len(agentic_main.ALLOWED_OPERATIONS)
            + len(agentic_main.ENTITY_SUMMARY_CONFIG)
        )
        self.assertEqual(body["file_count"], expected_count)

    def test_fixed_files_are_present_with_markdown_content_type(self):
        self._authed_request(body={})
        response = self.controller.okf_bundle()
        body = self._body(response)
        for path in ("index.md", "log.md", "business/company.md", "business/capabilities.md"):
            okf_file = self._find_file(body, path)
            self.assertIsNotNone(okf_file, f"expected {path} in bundle")
            self.assertEqual(okf_file["content_type"], "text/markdown; charset=utf-8")

    def test_domain_and_operation_files_cover_the_catalogs(self):
        self._authed_request(body={})
        response = self.controller.okf_bundle()
        body = self._body(response)
        self.assertIsNotNone(self._find_file(body, "domains/contacts.md"))
        self.assertIsNotNone(self._find_file(body, "domains/crm_pipeline.md"))
        first_operation = agentic_main.ALLOWED_OPERATIONS[0]
        self.assertIsNotNone(self._find_file(body, f"operations/{first_operation['name']}.md"))

    def test_sample_limit_caps_domain_examples_at_requested_value(self):
        self._authed_request(body={"sample_limit": 1})
        response = self.controller.okf_bundle()
        body = self._body(response)
        sample = self._domain_file_sample(body, "domains/contacts.md")
        self.assertLessEqual(len(sample), 1)

    def test_sample_limit_is_capped_at_ten_even_when_requested_higher(self):
        self._authed_request(body={"sample_limit": 9999})
        response = self.controller.okf_bundle()
        body = self._body(response)
        sample = self._domain_file_sample(body, "domains/contacts.md")
        self.assertLessEqual(len(sample), 10)


@tagged("agentic_headless", "post_install", "-at_install")
class TestModuleInstallStatusDispatch(_ControllerDispatchTestCase):
    """`/agentic/v1/module_install_status` (AH-0147) had helper-level
    coverage only (`test_module_install_status.py` exercises
    `module_install_status_summary()` directly), never through the bound
    route -- the gap AH-0198's daily note named as the best next target
    after `okf_bundle`.

    These tests drive the actual route, so they also prove the parts the
    helper-level test can't: `missing_approval_reference`/`approval_not_found`
    error shapes, that an approval's linked `scheduled_cron_id` is read back
    into the response's `scheduled_job` block, and that `approval_request`
    in the response includes the execution result once consumed.
    """

    def setUp(self):
        super().setUp()
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "correct-key"

    def _authed_request(self, body=None, headers=None):
        merged_headers = {"Authorization": "Bearer correct-key"}
        merged_headers.update(headers or {})
        self._set_request(body=body, headers=merged_headers)

    def _make_approval(self, status, modules=None):
        modules = modules if modules is not None else ["hr"]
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

    def test_missing_auth_returns_401(self):
        self._set_request(body={"approval_reference": "AHR-000001"})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_missing_approval_reference_returns_400(self):
        self._authed_request(body={})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["error"]["code"], "missing_approval_reference")

    def test_unknown_approval_reference_returns_404(self):
        self._authed_request(body={"approval_reference": "AHR-999999"})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(body["error"]["code"], "approval_not_found")

    def test_pending_approval_reports_pending_summary(self):
        record = self._make_approval("pending")
        self._authed_request(body={"approval_reference": record.approval_reference})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status_summary"], "pending_approval")
        self.assertIsNone(body["scheduled_job"])
        self.assertEqual(body["approval_request"]["approval_reference"], record.approval_reference)

    def test_approved_with_scheduled_cron_reports_scheduled_job(self):
        record = self._make_approval("approved")
        cron = self.env["ir.cron"].sudo().create({
            "name": "Test module install cron",
            "model_id": self.env["ir.model"]._get_id("agentic.approval.request"),
            "state": "code",
            "code": "pass",
            "active": True,
        })
        record.write({"scheduled_cron_id": cron.id})

        self._authed_request(body={"approval_reference": record.approval_reference})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["status_summary"], "scheduled_pending")
        self.assertEqual(body["scheduled_job"]["cron_id"], cron.id)
        self.assertEqual(body["scheduled_job"]["failure_count"], 0)

    def test_consumed_approval_reports_consumed_with_execution_result(self):
        record = self._make_approval("approved")
        record.action_mark_consumed(execution_result_json=json.dumps({"executed_count": 1}))

        self._authed_request(body={"approval_reference": record.approval_reference})
        response = self.controller.module_install_status()
        body = self._body(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["status_summary"], "consumed")
        self.assertEqual(body["approval_request"]["execution_result"], {"executed_count": 1})


@tagged("agentic_headless", "post_install", "-at_install")
class TestMobileApprovalsDispatch(_ControllerDispatchTestCase):
    """`/agentic/ui/approvals` (AH-0109) had zero dispatch-level coverage --
    the last route family AH-0199's daily note flagged as untested. Unlike
    every other route covered by this file, it is `type="http"` with
    `auth="user"` rather than a JSON route guarded by `require_api_key`, so
    there is no auth-guard case to pin here: Odoo's own session-auth layer
    rejects unauthenticated requests before the controller method ever
    runs. The method reads query params off `request.params` (not a JSON
    body), so these tests set that dict directly instead of using
    `_set_request`'s `body=` path.

    Only the GET list route (`mobile_approvals`) is covered here. The four
    POST action routes (`demo`, `approve`, `reject`, `execute`) are covered
    by the dedicated classes below -- they needed `_RequestStub.redirect`
    and `_HttpRequestStub.remote_addr`/`user_agent` stubs this base class
    didn't have until now.
    """

    def setUp(self):
        super().setUp()
        # This dev database carries real `agentic.approval.request` records
        # from the daily loop's own manual smoke tests and demo seed data
        # (AH-0109/AH-0203). Unlike every other model this file's tests
        # touch, `mobile_approvals` has no auth-scoped/company-scoped filter
        # to pin against -- it's a plain `search([], limit=20)` -- so the
        # empty-state and scoping assertions below need a clean slate,
        # not a narrower domain. TransactionCase rolls this back after
        # each test.
        self.env["agentic.approval.request"].search([]).unlink()

    def _make_approval(self, status="pending", goal="Escalate demo customer", risk="medium"):
        return self.env["agentic.approval.request"].create({
            "name": goal,
            "goal": goal,
            "status": status,
            "risk": risk,
            "requested_by": "test-suite",
            "plan_json": json.dumps({"operations": []}),
            "normalized_operations_json": json.dumps([]),
        })

    def _get(self, params=None):
        self.request_stub.params = dict(params or {})
        return self.controller.mobile_approvals()

    def test_empty_list_renders_empty_state(self):
        response = self._get()
        self.assertIsInstance(response, Response)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.content_type)
        html = response.get_data(as_text=True)
        self.assertIn("No approval requests yet", html)

    def test_pending_record_renders_card_with_approve_and_reject_buttons(self):
        record = self._make_approval(status="pending", goal="Escalate Glob.ai demo customer follow-up")
        html = self._get().get_data(as_text=True)
        self.assertIn(record.approval_reference, html)
        self.assertIn("Escalate Glob.ai demo customer follow-up", html)
        self.assertIn(f"/agentic/ui/approvals/{record.id}/approve", html)
        self.assertIn(f"/agentic/ui/approvals/{record.id}/reject", html)
        self.assertNotIn(f"/agentic/ui/approvals/{record.id}/execute", html)

    def test_approved_record_renders_execute_button_only(self):
        record = self._make_approval(status="approved")
        html = self._get().get_data(as_text=True)
        self.assertIn(f"/agentic/ui/approvals/{record.id}/execute", html)
        self.assertNotIn(f"/agentic/ui/approvals/{record.id}/approve", html)
        self.assertNotIn(f"/agentic/ui/approvals/{record.id}/reject", html)

    def test_consumed_record_renders_no_action_buttons(self):
        record = self._make_approval(status="approved")
        record.action_mark_consumed(execution_result_json=json.dumps({"executed_count": 0}))
        html = self._get().get_data(as_text=True)
        self.assertIn(record.approval_reference, html)
        self.assertNotIn(f"/agentic/ui/approvals/{record.id}/approve", html)
        self.assertNotIn(f"/agentic/ui/approvals/{record.id}/execute", html)

    def test_approval_reference_param_scopes_results_to_one_record(self):
        matching = self._make_approval(goal="Matches the filter")
        other = self._make_approval(goal="Should be excluded")
        html = self._get({"approval_reference": matching.approval_reference}).get_data(as_text=True)
        self.assertIn("Matches the filter", html)
        self.assertNotIn("Should be excluded", html)

    def test_unknown_approval_reference_param_renders_empty_state(self):
        self._make_approval()
        html = self._get({"approval_reference": "AHR-999999"}).get_data(as_text=True)
        self.assertIn("No approval requests yet", html)

    def test_notice_and_error_params_render_as_escaped_html(self):
        html = self._get({
            "notice": "Approved AHR-000001.",
            "error": "<b>boom</b>",
        }).get_data(as_text=True)
        self.assertIn('<div class="notice">Approved AHR-000001.</div>', html)
        self.assertIn('<div class="error">&lt;b&gt;boom&lt;/b&gt;</div>', html)

    def test_no_notice_or_error_params_omit_those_divs(self):
        html = self._get().get_data(as_text=True)
        self.assertNotIn('class="notice"', html)
        self.assertNotIn('class="error"', html)


@tagged("agentic_headless", "post_install", "-at_install")
class TestMobileCreateDemoApprovalDispatch(_ControllerDispatchTestCase):
    """`/agentic/ui/approvals/demo` (AH-0109). Builds a demo write operation
    (res.partner or crm.lead, whichever `demo_write_operation` picks) and
    submits it as a brand-new pending approval, then redirects back to the
    list with `approval_reference`/`notice` set."""

    def test_approval_queue_unavailable_redirects_with_error(self):
        with patch.object(agentic_main, "approval_queue_available", return_value=False):
            response = self.controller.mobile_create_demo_approval()
        _, params = self._redirect_params(response)
        self.assertNotIn("approval_reference", params)
        self.assertEqual(params["error"], "Approval queue is not installed yet.")

    def test_creates_pending_approval_and_redirects_with_reference_and_notice(self):
        before = self.env["agentic.approval.request"].search([])
        response = self.controller.mobile_create_demo_approval()
        _, params = self._redirect_params(response)

        created = self.env["agentic.approval.request"].search([]) - before
        self.assertEqual(len(created), 1)
        self.assertEqual(created.status, "pending")
        self.assertEqual(created.requested_by, self.env.user.display_name)
        self.assertEqual(params["approval_reference"], created.approval_reference)
        self.assertIn(created.approval_reference, params["notice"])
        operations = json.loads(created.normalized_operations_json)
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["operation"], "write")


@tagged("agentic_headless", "post_install", "-at_install")
class TestMobileApproveApprovalDispatch(_ControllerDispatchTestCase):
    """`/agentic/ui/approvals/<id>/approve` (AH-0109)."""

    def _make_approval(self, status="pending"):
        return self.env["agentic.approval.request"].create({
            "name": "Escalate demo customer",
            "goal": "Escalate demo customer",
            "status": status,
            "risk": "medium",
            "requested_by": "test-suite",
            "plan_json": json.dumps({"operations": []}),
            "normalized_operations_json": json.dumps([]),
        })

    def test_unknown_id_redirects_with_error(self):
        response = self.controller.mobile_approve_approval(approval_id=999999)
        _, params = self._redirect_params(response)
        self.assertEqual(params["error"], "Approval request not found.")
        self.assertNotIn("approval_reference", params)

    def test_non_pending_redirects_with_error_and_leaves_status_unchanged(self):
        record = self._make_approval(status="rejected")
        response = self.controller.mobile_approve_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["approval_reference"], record.approval_reference)
        self.assertEqual(params["error"], f"{record.approval_reference} is rejected.")
        self.assertEqual(record.status, "rejected")

    def test_pending_approves_and_redirects_with_notice(self):
        record = self._make_approval(status="pending")
        response = self.controller.mobile_approve_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["approval_reference"], record.approval_reference)
        self.assertEqual(params["notice"], f"Approved {record.approval_reference}.")
        self.assertEqual(record.status, "approved")
        self.assertEqual(record.approved_by_id.id, self.env.user.id)


@tagged("agentic_headless", "post_install", "-at_install")
class TestMobileRejectApprovalDispatch(_ControllerDispatchTestCase):
    """`/agentic/ui/approvals/<id>/reject` (AH-0109)."""

    def _make_approval(self, status="pending"):
        return self.env["agentic.approval.request"].create({
            "name": "Escalate demo customer",
            "goal": "Escalate demo customer",
            "status": status,
            "risk": "medium",
            "requested_by": "test-suite",
            "plan_json": json.dumps({"operations": []}),
            "normalized_operations_json": json.dumps([]),
        })

    def test_unknown_id_redirects_with_error(self):
        response = self.controller.mobile_reject_approval(approval_id=999999)
        _, params = self._redirect_params(response)
        self.assertEqual(params["error"], "Approval request not found.")

    def test_non_pending_redirects_with_error_and_leaves_status_unchanged(self):
        record = self._make_approval(status="approved")
        response = self.controller.mobile_reject_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["error"], f"{record.approval_reference} is approved.")
        self.assertEqual(record.status, "approved")

    def test_pending_rejects_with_custom_reason_and_redirects_with_notice(self):
        record = self._make_approval(status="pending")
        self.request_stub.params = {"rejection_reason": "Not a real customer risk."}
        response = self.controller.mobile_reject_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["notice"], f"Rejected {record.approval_reference}.")
        self.assertEqual(record.status, "rejected")
        self.assertEqual(record.rejection_reason, "Not a real customer risk.")

    def test_pending_rejects_with_default_reason_when_param_missing(self):
        record = self._make_approval(status="pending")
        response = self.controller.mobile_reject_approval(approval_id=record.id)
        self._redirect_params(response)
        self.assertEqual(record.status, "rejected")
        self.assertEqual(record.rejection_reason, "Rejected from mobile review UI.")


@tagged("agentic_headless", "post_install", "-at_install")
class TestMobileExecuteApprovalDispatch(_ControllerDispatchTestCase):
    """`/agentic/ui/approvals/<id>/execute` (AH-0109). The only one of the
    four POST routes that also reads `request.httprequest.remote_addr`/
    `user_agent` (via `log_ui_execution`), and writes a real
    `agentic.request.log` audit row."""

    def setUp(self):
        super().setUp()
        self.partner = self.env["res.partner"].create({
            "name": "Mobile Execute Test Customer",
            "comment": "before execute",
        })

    def _make_approval(self, operation, status="approved"):
        normalized = [operation]
        return self.env["agentic.approval.request"].create({
            "name": "Mobile execute test",
            "goal": "Mobile execute test",
            "status": status,
            "risk": "medium",
            "requested_by": "test-suite",
            "plan_json": json.dumps({"operations": normalized}),
            "normalized_operations_json": json.dumps(normalized),
        })

    def _write_operation(self, **payload_overrides):
        payload = {"ids": [self.partner.id], "values": {"comment": "approved via mobile UI"}}
        payload.update(payload_overrides)
        return {"index": 0, "operation": "write", "model": "res.partner", "payload": payload}

    def test_unknown_id_redirects_with_error(self):
        response = self.controller.mobile_execute_approval(approval_id=999999)
        _, params = self._redirect_params(response)
        self.assertEqual(params["error"], "Approval request not found.")

    def test_not_approved_redirects_with_error(self):
        record = self._make_approval(self._write_operation(), status="pending")
        response = self.controller.mobile_execute_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["approval_reference"], record.approval_reference)
        self.assertEqual(params["error"], f"{record.approval_reference} must be approved before execution.")
        self.assertEqual(record.status, "pending")

    def test_approved_executes_writes_record_marks_consumed_and_logs_audit_row(self):
        record = self._make_approval(self._write_operation())
        response = self.controller.mobile_execute_approval(approval_id=record.id)
        _, params = self._redirect_params(response)

        self.assertEqual(params["approval_reference"], record.approval_reference)
        self.assertIn(record.approval_reference, params["notice"])
        self.assertEqual(record.status, "consumed")
        self.assertIn("approved via mobile UI", str(self.partner.comment))

        log = self.env["agentic.request.log"].search([
            ("endpoint", "=", "/agentic/ui/approvals/execute"),
        ], limit=1)
        self.assertTrue(log)
        self.assertEqual(log.remote_addr, "127.0.0.1")
        self.assertEqual(log.user_agent, "dispatch-test-agent/1.0")
        response_payload = json.loads(log.response_json)
        self.assertEqual(response_payload["approval_reference"], record.approval_reference)
        self.assertEqual(response_payload["executed_count"], 1)

    def test_execution_plan_error_redirects_with_error_and_leaves_approved(self):
        record = self._make_approval(self._write_operation(ids="not-a-list"))
        response = self.controller.mobile_execute_approval(approval_id=record.id)
        _, params = self._redirect_params(response)
        self.assertEqual(params["approval_reference"], record.approval_reference)
        self.assertEqual(params["error"], "invalid_ids: Operation 0 expected integer list field 'ids'.")
        self.assertEqual(record.status, "approved")
