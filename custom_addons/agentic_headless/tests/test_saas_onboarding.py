from unittest.mock import patch

from odoo.tests.common import BaseCase, tagged

from odoo.addons.agentic_headless.controllers import main as agentic_main
from odoo.addons.agentic_headless.controllers.main import (
    compute_saas_onboarding_install_order,
    saas_onboarding_gap_for_unavailable_models,
)


@tagged("agentic_headless", "post_install", "-at_install")
class TestSaasOnboardingInstallOrder(BaseCase):
    """Native coverage for compute_saas_onboarding_install_order().

    Pure function (no odoo.env access), previously only exercised by
    throwaway standalone harness scripts. Complements test_risk_classifier.py
    and test_nl_search.py.
    """

    def test_single_module_no_deps(self):
        self.assertEqual(compute_saas_onboarding_install_order(["crm"]), ["crm"])

    def test_dependency_ordered_before_dependent(self):
        # mrp depends on stock + purchase
        order = compute_saas_onboarding_install_order(["mrp", "stock", "purchase"])
        self.assertLess(order.index("stock"), order.index("mrp"))
        self.assertLess(order.index("purchase"), order.index("mrp"))

    def test_dependency_not_in_gap_set_is_excluded_from_ordering(self):
        # mrp depends on stock+purchase, but only mrp is a gap (stock/purchase
        # already installed) so ordering must not require them present.
        order = compute_saas_onboarding_install_order(["mrp"])
        self.assertEqual(order, ["mrp"])

    def test_independent_modules_preserve_relative_order(self):
        order = compute_saas_onboarding_install_order(["crm", "project", "hr"])
        self.assertEqual(order, ["crm", "project", "hr"])

    def test_sale_management_depends_on_account(self):
        order = compute_saas_onboarding_install_order(["sale_management", "account"])
        self.assertLess(order.index("account"), order.index("sale_management"))

    def test_empty_input_returns_empty_list(self):
        self.assertEqual(compute_saas_onboarding_install_order([]), [])

    def test_no_duplicate_entries_in_output(self):
        order = compute_saas_onboarding_install_order(["mrp", "stock", "purchase", "mrp"])
        self.assertEqual(len(order), len(set(order)))


@tagged("agentic_headless", "post_install", "-at_install")
class TestSaasOnboardingGapForUnavailableModels(BaseCase):
    """Native coverage for saas_onboarding_gap_for_unavailable_models().

    installed_modules() reads request.env, which is not available inside
    BaseCase; patched at the module level so these tests exercise the real
    gap/ordering/narrative logic without needing an HTTP request context.
    """

    def test_multi_module_gap(self):
        with patch.object(agentic_main, "installed_modules", return_value=[]):
            result = saas_onboarding_gap_for_unavailable_models(["mrp.production", "stock.picking"])
        self.assertIsNotNone(result)
        self.assertEqual(set(result["required_modules"]), {"mrp", "stock"})
        self.assertIn("mrp", result["install_order"])
        self.assertIn("stock", result["install_order"])
        self.assertLess(result["install_order"].index("stock"), result["install_order"].index("mrp"))

    def test_single_module_gap(self):
        with patch.object(agentic_main, "installed_modules", return_value=["stock", "purchase"]):
            result = saas_onboarding_gap_for_unavailable_models(["mrp.production"])
        self.assertIsNotNone(result)
        self.assertEqual(result["required_modules"], ["mrp"])
        self.assertEqual(result["install_order"], ["mrp"])
        gap = result["gaps"][0]
        self.assertEqual(gap["module"], "mrp")
        self.assertEqual(gap["domain"], "Manufacturing")

    def test_unmapped_model_returns_none(self):
        with patch.object(agentic_main, "installed_modules", return_value=[]):
            result = saas_onboarding_gap_for_unavailable_models(["unknown.model"])
        self.assertIsNone(result)

    def test_already_installed_module_yields_empty_install_order(self):
        with patch.object(agentic_main, "installed_modules", return_value=["mrp", "stock", "purchase"]):
            result = saas_onboarding_gap_for_unavailable_models(["mrp.production"])
        self.assertIsNotNone(result)
        self.assertEqual(result["required_modules"], ["mrp"])
        self.assertEqual(result["install_order"], [])
        self.assertEqual(result["gaps"], [])
        self.assertIn("check the Odoo module state directly", result["narrative"])

    def test_empty_input_returns_none(self):
        with patch.object(agentic_main, "installed_modules", return_value=[]):
            result = saas_onboarding_gap_for_unavailable_models([])
        self.assertIsNone(result)

    def test_narrative_mentions_saas_onboarding_endpoint(self):
        with patch.object(agentic_main, "installed_modules", return_value=[]):
            result = saas_onboarding_gap_for_unavailable_models(["crm.lead"])
        self.assertIn("/agentic/v1/saas_onboarding", result["narrative"])
