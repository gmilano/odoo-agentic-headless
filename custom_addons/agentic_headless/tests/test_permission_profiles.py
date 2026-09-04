import os

from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import (
    active_profile_name,
    enforce_profile,
    parse_api_key_map,
    require_api_key,
    resolve_active_profile,
)

_ENV_KEYS = (
    "AGENTIC_HEADLESS_API_KEY",
    "AGENTIC_HEADLESS_API_KEYS",
    "AGENTIC_HEADLESS_PROFILE",
)


@tagged("agentic_headless", "post_install", "-at_install")
class _PermissionProfileTestCase(TransactionCase):
    """Shared setup: stub odoo.http.request (headers/env) so the permission-
    profile helpers -- which read request.httprequest.headers and os.getenv,
    the authorization gate wired up in AH-0104/AH-0110 -- can run inside a
    plain TransactionCase, mirroring the request-stub pattern established in
    test_company_scope.py. These helpers previously had zero native test
    coverage despite being the controller dispatch path's authorization
    boundary (every create/write/execute_plan/call route calls
    enforce_profile() before doing anything else).
    """

    def setUp(self):
        super().setUp()

        class _RequestStub:
            pass

        self.request_stub = _RequestStub()
        self.request_stub.env = self.env
        self.request_stub.httprequest = _HttpRequestStub()
        patcher = patch.object(agentic_main, "request", self.request_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Ensure a clean, deterministic env for every test regardless of
        # what the host shell/container has set (dev-compose sets a real
        # AGENTIC_HEADLESS_API_KEY for live HTTP smoke testing).
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _set_headers(self, **headers):
        self.request_stub.httprequest.headers = dict(headers)


class _HttpRequestStub:
    def __init__(self):
        self.headers = {}


@tagged("agentic_headless", "post_install", "-at_install")
class TestParseApiKeyMap(_PermissionProfileTestCase):

    def test_empty_env_returns_empty_map(self):
        self.assertEqual(parse_api_key_map(), {})

    def test_parses_multiple_key_profile_pairs(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive, k2:ops , k3:FINANCE"
        self.assertEqual(
            parse_api_key_map(),
            {"k1": "executive", "k2": "ops", "k3": "finance"},
        )

    def test_entries_without_colon_are_skipped(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive,malformed,k2:ops"
        self.assertEqual(parse_api_key_map(), {"k1": "executive", "k2": "ops"})

    def test_blank_token_or_profile_is_skipped(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = ":executive,k1:,k2:ops"
        self.assertEqual(parse_api_key_map(), {"k2": "ops"})


@tagged("agentic_headless", "post_install", "-at_install")
class TestRequireApiKey(_PermissionProfileTestCase):

    def test_legacy_mode_missing_configured_key_returns_503(self):
        self._set_headers(Authorization="Bearer anything")
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 503)

    def test_legacy_mode_correct_token_authenticates(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "secret-token"
        self._set_headers(Authorization="Bearer secret-token")
        self.assertIsNone(require_api_key())

    def test_legacy_mode_wrong_token_returns_401(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "secret-token"
        self._set_headers(Authorization="Bearer wrong-token")
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 401)

    def test_legacy_mode_missing_header_returns_401(self):
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "secret-token"
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 401)

    def test_multi_key_mode_valid_token_authenticates(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive,k2:ops"
        self._set_headers(Authorization="Bearer k1")
        self.assertIsNone(require_api_key())

    def test_multi_key_mode_unknown_token_returns_401(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive"
        self._set_headers(Authorization="Bearer not-in-map")
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 401)

    def test_multi_key_mode_token_bound_to_unknown_profile_returns_503(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:not_a_real_profile"
        self._set_headers(Authorization="Bearer k1")
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 503)

    def test_multi_key_mode_ignores_legacy_single_key_env(self):
        # When AGENTIC_HEADLESS_API_KEYS is set, the legacy single-key env
        # must not be consulted as a fallback -- a key not in the map is
        # always rejected, even if it happens to equal the legacy secret.
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive"
        os.environ["AGENTIC_HEADLESS_API_KEY"] = "legacy-secret"
        self._set_headers(Authorization="Bearer legacy-secret")
        response = require_api_key()
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 401)


@tagged("agentic_headless", "post_install", "-at_install")
class TestResolveActiveProfile(_PermissionProfileTestCase):

    def test_multi_key_mode_locks_profile_to_bound_key(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:finance"
        self._set_headers(Authorization="Bearer k1", **{"X-Agentic-Profile": "admin"})
        name, profile, error = resolve_active_profile()
        # X-Agentic-Profile must be ignored in multi-key mode -- the whole
        # point of AH-0110 is that callers cannot self-escalate via header.
        self.assertIsNone(error)
        self.assertEqual(name, "finance")
        self.assertTrue(profile["allow_financial"])

    def test_multi_key_mode_unbound_token_falls_back_to_default_profile(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:finance"
        self._set_headers(Authorization="Bearer unbound-token")
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "admin")

    def test_header_selects_profile_in_legacy_mode(self):
        self._set_headers(**{"X-Agentic-Profile": "ops"})
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "ops")
        self.assertFalse(profile["allow_financial"])

    def test_env_selects_profile_when_no_header(self):
        os.environ["AGENTIC_HEADLESS_PROFILE"] = "executive"
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "executive")

    def test_header_takes_precedence_over_env(self):
        os.environ["AGENTIC_HEADLESS_PROFILE"] = "executive"
        self._set_headers(**{"X-Agentic-Profile": "ops"})
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "ops")

    def test_no_header_or_env_defaults_to_admin(self):
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "admin")
        self.assertEqual(profile["operations"], "*")

    def test_unknown_profile_header_returns_403_error(self):
        self._set_headers(**{"X-Agentic-Profile": "not_a_real_profile"})
        name, profile, error = resolve_active_profile()
        self.assertIsNone(profile)
        self.assertIsNotNone(error)
        self.assertEqual(error.status_code, 403)

    def test_profile_header_is_case_insensitive(self):
        self._set_headers(**{"X-Agentic-Profile": "OPS"})
        name, profile, error = resolve_active_profile()
        self.assertIsNone(error)
        self.assertEqual(name, "ops")


@tagged("agentic_headless", "post_install", "-at_install")
class TestEnforceProfile(_PermissionProfileTestCase):

    def test_admin_default_may_use_any_operation(self):
        self.assertIsNone(enforce_profile("call"))
        self.assertIsNone(enforce_profile("create", financial=True))

    def test_executive_may_use_read_plan_operations(self):
        self._set_headers(**{"X-Agentic-Profile": "executive"})
        self.assertIsNone(enforce_profile("business_snapshot"))

    def test_executive_may_not_write(self):
        self._set_headers(**{"X-Agentic-Profile": "executive"})
        response = enforce_profile("create")
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 403)

    def test_ops_may_write_non_financial(self):
        self._set_headers(**{"X-Agentic-Profile": "ops"})
        self.assertIsNone(enforce_profile("create", financial=False))

    def test_ops_may_not_write_financial(self):
        self._set_headers(**{"X-Agentic-Profile": "ops"})
        response = enforce_profile("create", financial=True)
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 403)
        body = response.get_data(as_text=True)
        self.assertIn("financial_not_permitted_for_profile", body)

    def test_ops_may_not_call(self):
        self._set_headers(**{"X-Agentic-Profile": "ops"})
        response = enforce_profile("call")
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 403)

    def test_finance_may_write_financial(self):
        self._set_headers(**{"X-Agentic-Profile": "finance"})
        self.assertIsNone(enforce_profile("write", financial=True))

    def test_unknown_profile_propagates_resolve_error(self):
        self._set_headers(**{"X-Agentic-Profile": "not_a_real_profile"})
        response = enforce_profile("create")
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 403)


@tagged("agentic_headless", "post_install", "-at_install")
class TestActiveProfileName(_PermissionProfileTestCase):

    def test_defaults_to_admin(self):
        self.assertEqual(active_profile_name(), "admin")

    def test_multi_key_mode_uses_bound_profile(self):
        os.environ["AGENTIC_HEADLESS_API_KEYS"] = "k1:executive"
        self._set_headers(Authorization="Bearer k1")
        self.assertEqual(active_profile_name(), "executive")

    def test_legacy_mode_uses_header(self):
        self._set_headers(**{"X-Agentic-Profile": "finance"})
        self.assertEqual(active_profile_name(), "finance")
