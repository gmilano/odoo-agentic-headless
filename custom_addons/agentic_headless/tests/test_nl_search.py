from odoo.tests.common import BaseCase, tagged

from odoo.addons.agentic_headless.controllers.main import parse_nl_search_query


@tagged("agentic_headless", "post_install", "-at_install")
class TestNlSearchParser(BaseCase):
    """Native Odoo test-runner coverage for parse_nl_search_query().

    Companion to TestRiskClassifier: replaces a throwaway daily standalone
    harness with a repeatable suite runnable via
    `odoo -u agentic_headless --test-enable --test-tags agentic_headless
    --stop-after-init`.
    """

    def test_overdue_invoices(self):
        result = parse_nl_search_query("show me overdue invoices")
        self.assertEqual(result["entity"]["model"], "account.move")
        self.assertIn(("state", "=", "posted"), result["domain"])
        self.assertIn(("payment_state", "not in", ["paid", "in_payment"]), result["domain"])
        due_clauses = [d for d in result["domain"] if d[0] == "invoice_date_due"]
        self.assertTrue(due_clauses, "expected an invoice_date_due clause in the domain")
        self.assertEqual(due_clauses[0][1], "<")

    def test_confirmed_sale_orders_above_amount(self):
        result = parse_nl_search_query("confirmed sale orders above 10000")
        self.assertEqual(result["entity"]["model"], "sale.order")
        self.assertIn(("state", "=", "sale"), result["domain"])
        self.assertIn(("amount_total", ">=", 10000.0), result["domain"])

    def test_amount_shorthand_k(self):
        result = parse_nl_search_query("products below 5k")
        self.assertEqual(result["entity"]["model"], "product.product")
        self.assertIn(("list_price", "<=", 5000.0), result["domain"])

    def test_won_crm_opportunities(self):
        result = parse_nl_search_query("won opportunities")
        self.assertEqual(result["entity"]["model"], "crm.lead")
        self.assertIn(("probability", "=", 100), result["domain"])

    def test_pending_deliveries(self):
        result = parse_nl_search_query("pending deliveries")
        self.assertEqual(result["entity"]["model"], "stock.picking")
        self.assertIn(("state", "in", ["waiting", "confirmed", "assigned"]), result["domain"])

    def test_quoted_partner_name(self):
        result = parse_nl_search_query('invoices for "Acme Corp"')
        self.assertEqual(result["entity"]["model"], "account.move")
        self.assertIn(("partner_id.name", "ilike", "Acme Corp"), result["domain"])

    def test_named_partner_without_quotes(self):
        result = parse_nl_search_query("sale orders for Acme Corp")
        self.assertIn(("partner_id.name", "ilike", "Acme Corp"), result["domain"])

    def test_time_window_last_n_days(self):
        result = parse_nl_search_query("purchase orders from the last 7 days")
        time_filters = [f for f in result["interpretation"]["filters_applied"] if f.startswith("time:")]
        self.assertTrue(time_filters)
        self.assertIn("last 7 days", time_filters[0])

    def test_no_match_falls_back_to_customers(self):
        result = parse_nl_search_query("something completely unrelated to any entity")
        self.assertEqual(result["entity"]["model"], "res.partner")
        self.assertIsNone(result["entity"]["matched_keyword"])

    def test_employees_entity(self):
        result = parse_nl_search_query("list active employees")
        self.assertEqual(result["entity"]["model"], "hr.employee")
        self.assertIn(("active", "=", True), result["domain"])

    def test_unpaid_invoices(self):
        result = parse_nl_search_query("unpaid invoices")
        self.assertEqual(result["entity"]["model"], "account.move")
        self.assertIn(("state", "=", "posted"), result["domain"])
