#!/usr/bin/env python3
"""Standalone harness for parse_nl_search_query — no Odoo runtime needed.

Stubs out the odoo_fields and timedelta dependencies so the parser logic
can be tested directly against expected domain fragments.
"""
import re
import sys
from datetime import datetime, timedelta

# ── Odoo stubs ────────────────────────────────────────────────────────────────

class _FakeDate:
    @staticmethod
    def today():
        return datetime.now().date()

class _FakeDatetime:
    @staticmethod
    def now():
        return datetime.now()

    @staticmethod
    def to_string(dt):
        return dt.strftime("%Y-%m-%d %H:%M:%S")

class odoo_fields:
    Date = _FakeDate
    Datetime = _FakeDatetime

# ── Inline the helpers from main.py (without Odoo imports) ───────────────────

def normalize_text(value):
    return " ".join(str(value or "").lower().split())

NL_SEARCH_ENTITIES = [
    {
        "label": "invoices / bills",
        "model": "account.move",
        "keywords": [
            "invoice", "invoices", "bill", "bills", "receivable", "receivables",
            "payable", "payables", "account move", "account.move", "payment",
        ],
        "base_domain": [("move_type", "in", ["out_invoice", "in_invoice", "out_refund", "in_refund"])],
        "key_fields": ["id", "name", "partner_id", "move_type", "state", "payment_state",
                       "amount_total", "invoice_date", "invoice_date_due"],
        "time_field": "invoice_date",
        "partner_field": "partner_id.name",
        "amount_field": "amount_total",
        "overdue_domain": True,
        "status_map": {
            "draft": [("state", "=", "draft")],
            "posted": [("state", "=", "posted")],
            "confirmed": [("state", "=", "posted")],
            "paid": [("payment_state", "=", "paid")],
            "unpaid": [("payment_state", "not in", ["paid", "in_payment"]), ("state", "=", "posted")],
            "outstanding": [("payment_state", "not in", ["paid", "in_payment"]), ("state", "=", "posted")],
            "open": [("payment_state", "not in", ["paid", "in_payment"]), ("state", "=", "posted")],
            "cancelled": [("state", "=", "cancel")],
        },
    },
    {
        "label": "sale orders",
        "model": "sale.order",
        "keywords": [
            "sale order", "sale orders", "sales order", "sales orders",
            "quotation", "quotations", "sale.order", "customer order", "customer orders",
        ],
        "base_domain": [],
        "key_fields": ["id", "name", "partner_id", "state", "amount_total", "date_order"],
        "time_field": "date_order",
        "partner_field": "partner_id.name",
        "amount_field": "amount_total",
        "status_map": {
            "draft": [("state", "=", "draft")],
            "quotation": [("state", "=", "draft")],
            "sent": [("state", "=", "sent")],
            "confirmed": [("state", "=", "sale")],
            "sale": [("state", "=", "sale")],
            "done": [("state", "=", "done")],
            "locked": [("state", "=", "done")],
            "cancelled": [("state", "=", "cancel")],
            "open": [("state", "in", ["draft", "sent", "sale"])],
            "pending": [("state", "in", ["draft", "sent"])],
        },
    },
    {
        "label": "purchase orders",
        "model": "purchase.order",
        "keywords": [
            "purchase order", "purchase orders", "po", "rfq",
            "request for quotation", "purchase.order",
            "supplier order", "vendor order", "buying",
        ],
        "base_domain": [],
        "key_fields": ["id", "name", "partner_id", "state", "amount_total", "date_order"],
        "time_field": "date_order",
        "partner_field": "partner_id.name",
        "amount_field": "amount_total",
        "status_map": {
            "draft": [("state", "=", "draft")],
            "rfq": [("state", "=", "draft")],
            "sent": [("state", "=", "sent")],
            "confirmed": [("state", "=", "purchase")],
            "purchase": [("state", "=", "purchase")],
            "done": [("state", "=", "done")],
            "locked": [("state", "=", "done")],
            "cancelled": [("state", "=", "cancel")],
            "open": [("state", "in", ["draft", "sent", "purchase"])],
            "pending": [("state", "in", ["draft", "sent"])],
        },
    },
    {
        "label": "CRM opportunities",
        "model": "crm.lead",
        "keywords": [
            "opportunity", "opportunities", "crm", "lead", "leads",
            "pipeline", "deal", "deals", "crm.lead",
        ],
        "base_domain": [("type", "=", "opportunity")],
        "key_fields": ["id", "name", "partner_id", "stage_id", "probability",
                       "expected_revenue", "user_id", "date_deadline"],
        "time_field": "create_date",
        "partner_field": "partner_name",
        "amount_field": "expected_revenue",
        "status_map": {
            "open": [("active", "=", True), ("probability", "<", 100)],
            "active": [("active", "=", True)],
            "won": [("active", "=", True), ("probability", "=", 100)],
            "lost": [("active", "=", False)],
        },
    },
    {
        "label": "deliveries / shipments",
        "model": "stock.picking",
        "keywords": [
            "delivery", "deliveries", "shipment", "shipments", "picking", "pickings",
            "stock.picking", "transfer", "transfers", "outgoing", "incoming",
        ],
        "base_domain": [],
        "key_fields": ["id", "name", "partner_id", "state", "scheduled_date",
                       "date_done", "picking_type_id"],
        "time_field": "scheduled_date",
        "partner_field": "partner_id.name",
        "amount_field": None,
        "status_map": {
            "draft": [("state", "=", "draft")],
            "waiting": [("state", "=", "waiting")],
            "confirmed": [("state", "in", ["waiting", "confirmed"])],
            "assigned": [("state", "=", "assigned")],
            "ready": [("state", "=", "assigned")],
            "done": [("state", "=", "done")],
            "completed": [("state", "=", "done")],
            "cancelled": [("state", "=", "cancel")],
            "pending": [("state", "in", ["waiting", "confirmed", "assigned"])],
            "open": [("state", "in", ["waiting", "confirmed", "assigned"])],
        },
    },
    {
        "label": "customers / partners",
        "model": "res.partner",
        "keywords": [
            "customer", "customers", "client", "clients", "partner", "partners",
            "contact", "contacts", "res.partner",
        ],
        "base_domain": [("customer_rank", ">", 0)],
        "key_fields": ["id", "name", "email", "phone", "city", "country_id", "customer_rank"],
        "time_field": "create_date",
        "partner_field": "name",
        "amount_field": None,
        "status_map": {
            "active": [("active", "=", True)],
            "archived": [("active", "=", False)],
        },
    },
    {
        "label": "vendors / suppliers",
        "model": "res.partner",
        "keywords": ["vendor", "vendors", "supplier", "suppliers"],
        "base_domain": [("supplier_rank", ">", 0)],
        "key_fields": ["id", "name", "email", "phone", "city", "country_id", "supplier_rank"],
        "time_field": "create_date",
        "partner_field": "name",
        "amount_field": None,
        "status_map": {
            "active": [("active", "=", True)],
            "archived": [("active", "=", False)],
        },
    },
    {
        "label": "products",
        "model": "product.product",
        "keywords": [
            "product", "products", "item", "items", "sku", "product.product",
        ],
        "base_domain": [("active", "=", True)],
        "key_fields": ["id", "name", "default_code", "list_price", "qty_available", "categ_id"],
        "time_field": "create_date",
        "partner_field": None,
        "amount_field": "list_price",
        "status_map": {
            "active": [("active", "=", True)],
            "archived": [("active", "=", False)],
        },
    },
    {
        "label": "employees",
        "model": "hr.employee",
        "keywords": ["employee", "employees", "staff", "worker", "workers", "hr.employee"],
        "base_domain": [("active", "=", True)],
        "key_fields": ["id", "name", "department_id", "job_title", "work_email"],
        "time_field": "create_date",
        "partner_field": None,
        "amount_field": None,
        "status_map": {
            "active": [("active", "=", True)],
            "archived": [("active", "=", False)],
        },
    },
]


def parse_nl_search_query(text):
    q = normalize_text(text)
    domain = []
    filters = []

    entity = None
    best_len = -1
    for ent in NL_SEARCH_ENTITIES:
        for kw in ent["keywords"]:
            kw_norm = " ".join(kw.lower().split())
            if re.search(r"\b" + re.escape(kw_norm) + r"\b", q) and len(kw_norm) > best_len:
                entity = {k: list(v) if isinstance(v, list) else v for k, v in ent.items()}
                entity["matched_keyword"] = kw_norm
                best_len = len(kw_norm)
    if entity is None:
        entity = {k: list(v) if isinstance(v, list) else v for k, v in NL_SEARCH_ENTITIES[5].items()}
        entity["matched_keyword"] = None

    domain.extend(list(entity.get("base_domain") or []))

    status_map = entity.get("status_map") or {}
    status_applied = False

    if entity.get("overdue_domain") and re.search(r"\boverdue\b|\bpast\s*due\b|\blate\b", q):
        today_str = str(odoo_fields.Date.today())
        domain.extend([
            ("state", "=", "posted"),
            ("payment_state", "not in", ["paid", "in_payment"]),
            ("invoice_date_due", "<", today_str),
        ])
        filters.append("status: overdue (past due, not paid)")
        status_applied = True

    if not status_applied:
        matched_status = None
        for kw in sorted(status_map.keys(), key=len, reverse=True):
            if re.search(r"\b" + re.escape(kw) + r"\b", q):
                matched_status = kw
                break
        if matched_status:
            domain.extend(list(status_map[matched_status]))
            filters.append(f"status: {matched_status}")

    partner_field = entity.get("partner_field")
    name_match = None
    m_quoted = re.search(r'["\']([^"\']{2,})["\']', text)
    if m_quoted:
        name_match = m_quoted.group(1).strip()
    else:
        m_named = re.search(
            r'\b(?:for|from|by|of|named?|called|about|to)\s+([A-Z][A-Za-z0-9&.\s]{1,50}?)(?=\s+(?:that|which|where|with|in|on|at|and|or|above|below|over|under|this|last|today|yesterday)|\s*$)',
            text,
        )
        if m_named:
            name_match = m_named.group(1).strip()

    if name_match:
        search_field = partner_field if partner_field else "name"
        domain.append((search_field, "ilike", name_match))
        filters.append(f"name/partner: '{name_match}' (ilike {search_field})")

    time_field = entity.get("time_field") or "write_date"
    since_dt = None
    m_days = re.search(r"\blast\s+(\d+)\s+day", q)
    if m_days:
        since_dt = odoo_fields.Datetime.now() - timedelta(days=int(m_days.group(1)))
        filters.append(f"time: last {m_days.group(1)} days")
    elif re.search(r"\btoday\b", q):
        since_dt = odoo_fields.Datetime.now() - timedelta(days=1)
        filters.append("time: today (last 24h)")
    elif re.search(r"\byesterday\b", q):
        since_dt = odoo_fields.Datetime.now() - timedelta(days=2)
        filters.append("time: yesterday")
    elif re.search(r"\bthis\s+week\b|\blast\s+week\b", q):
        since_dt = odoo_fields.Datetime.now() - timedelta(days=7)
        filters.append("time: this week (last 7 days)")
    elif re.search(r"\bthis\s+month\b|\blast\s+month\b", q):
        since_dt = odoo_fields.Datetime.now() - timedelta(days=30)
        filters.append("time: this month (last 30 days)")

    if since_dt is not None:
        domain.append((time_field, ">=", odoo_fields.Datetime.to_string(since_dt)))

    amount_field = entity.get("amount_field")

    def parse_amount_str(s):
        s = s.lower().replace(",", "").strip()
        m = re.match(r"(\d+(?:\.\d+)?)\s*(k|m|thousand|million)?$", s)
        if not m:
            return None
        val = float(m.group(1))
        suffix = m.group(2) or ""
        if suffix in ("k", "thousand"):
            val *= 1000
        elif suffix in ("m", "million"):
            val *= 1000000
        return val

    if amount_field:
        m_above = re.search(
            r"\b(?:above|over|more\s+than|greater\s+than|exceeds?)\s+([\d,.]+\s*(?:k|m|thousand|million)?)\b", q
        )
        m_below = re.search(
            r"\b(?:below|under|less\s+than|lower\s+than)\s+([\d,.]+\s*(?:k|m|thousand|million)?)\b", q
        )
        if m_above:
            val = parse_amount_str(m_above.group(1))
            if val is not None:
                domain.append((amount_field, ">=", val))
                filters.append(f"amount: >= {val:,.0f}")
        elif m_below:
            val = parse_amount_str(m_below.group(1))
            if val is not None:
                domain.append((amount_field, "<=", val))
                filters.append(f"amount: <= {val:,.0f}")

    if not filters:
        filters.append("no specific filters — returning all records of this entity type")

    return {
        "entity": entity,
        "domain": domain,
        "interpretation": {
            "entity": entity["label"],
            "model": entity["model"],
            "matched_keyword": entity.get("matched_keyword"),
            "filters_applied": filters,
            "summary": "; ".join(filters),
        },
    }


# ── Test cases ────────────────────────────────────────────────────────────────

CASES = [
    # (query, expected_model, must_contain_domain_fragments, description)
    (
        "overdue invoices for TechCorp",
        "account.move",
        [("state", "=", "posted"), ("invoice_date_due", "<")],
        "overdue invoices with partner name",
    ),
    (
        "confirmed sale orders above 10000",
        "sale.order",
        [("state", "=", "sale"), ("amount_total", ">=", 10000.0)],
        "confirmed sale orders with amount filter",
    ),
    (
        "pending purchase orders from Globant this week",
        "purchase.order",
        [("date_order", ">=")],
        "pending purchase orders with time and partner",
    ),
    (
        "CRM opportunities won this month",
        "crm.lead",
        [("type", "=", "opportunity"), ("probability", "=", 100)],
        "won opportunities this month",
    ),
    (
        "pending deliveries",
        "stock.picking",
        [("state", "in", ["waiting", "confirmed", "assigned"])],
        "pending deliveries",
    ),
    (
        "customers",
        "res.partner",
        [("customer_rank", ">", 0)],
        "all customers (no extra filters)",
    ),
    (
        "unpaid invoices",
        "account.move",
        [("payment_state", "not in", ["paid", "in_payment"]), ("state", "=", "posted")],
        "unpaid invoices",
    ),
    (
        "products below 100",
        "product.product",
        [("list_price", "<=", 100.0)],
        "products with price filter",
    ),
    (
        "sale orders for \"Acme Corp\"",
        "sale.order",
        [("partner_id.name", "ilike", "Acme Corp")],
        "sale orders with quoted partner name",
    ),
    (
        "employees",
        "hr.employee",
        [("active", "=", True)],
        "all employees",
    ),
    (
        "invoices last 7 days",
        "account.move",
        [("invoice_date", ">=")],
        "invoices with time filter",
    ),
    (
        "purchase orders above 5k",
        "purchase.order",
        [("amount_total", ">=", 5000.0)],
        "purchase orders with 5k shorthand",
    ),
]


def domain_contains(domain, fragment):
    """Check that a domain contains a tuple matching the fragment (partial match on 3-tuples)."""
    for tup in domain:
        if not isinstance(tup, (list, tuple)) or len(tup) < 2:
            continue
        if tup[0] == fragment[0] and tup[1] == fragment[1]:
            if len(fragment) == 2:
                return True
            # For 3-tuple, compare value type/equality
            if len(fragment) == 3:
                if isinstance(fragment[2], float):
                    try:
                        return float(tup[2]) == fragment[2]
                    except (TypeError, ValueError):
                        return False
                return tup[2] == fragment[2]
    return False


passed = 0
failed = 0

for query, expected_model, must_have, desc in CASES:
    result = parse_nl_search_query(query)
    ok = True
    errors = []

    if result["entity"]["model"] != expected_model:
        ok = False
        errors.append(f"model: got {result['entity']['model']!r}, want {expected_model!r}")

    for frag in must_have:
        if not domain_contains(result["domain"], frag):
            ok = False
            errors.append(f"missing domain fragment {frag}")

    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {desc}")
    if not ok:
        for err in errors:
            print(f"       {err}")
        print(f"       domain={result['domain']}")
        print(f"       filters={result['interpretation']['filters_applied']}")
        failed += 1
    else:
        passed += 1

print(f"\n{passed}/{passed + failed} cases passed")
sys.exit(0 if failed == 0 else 1)
