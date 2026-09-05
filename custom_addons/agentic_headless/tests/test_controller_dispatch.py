import json
import os

from unittest.mock import patch

from odoo.http import Response
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import AgenticHeadlessController

_ENV_KEYS = (
    "AGENTIC_HEADLESS_API_KEY",
    "AGENTIC_HEADLESS_API_KEYS",
    "AGENTIC_HEADLESS_PROFILE",
)


class _HttpRequestStub:
    """Minimal stand-in for werkzeug's request object.

    Exposes just what the controller layer touches: ``headers`` (auth
    header lookup in require_api_key/resolve_active_profile), ``get_data``
    (read_json's JSON body decode), and ``path`` (log_api_response's
    operation-name derivation).
    """

    def __init__(self, body=None, path="/agentic/v1/test", headers=None):
        self.headers = dict(headers or {})
        self._body = json.dumps(body) if body is not None else "{}"
        self.path = path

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
            pass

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
