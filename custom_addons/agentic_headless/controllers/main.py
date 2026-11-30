import base64
import copy
import hashlib
import hmac
import json
import os
import time
from datetime import timedelta
from html import escape
from urllib.parse import quote

from odoo import SUPERUSER_ID
from odoo import fields as odoo_fields
from odoo import http
from odoo.exceptions import UserError
from odoo.http import Response, request


MAX_LIMIT = 200
SNAPSHOT_SAMPLE_LIMIT = 3
MAX_LOG_JSON_CHARS = 20000
MAX_AUDIT_LOG_LIMIT = 200
AUDIT_LOG_RETENTION_DAYS = 90
COMPANY_CURSOR_TTL_SECONDS = 900

ALLOWED_OPERATIONS = [
    {
        "name": "schema",
        "endpoint": "/agentic/v1/schema",
        "method": "POST",
        "risk": "low",
        "effect": "read_metadata",
    },
    {
        "name": "search_read",
        "endpoint": "/agentic/v1/search_read",
        "method": "POST",
        "risk": "low",
        "effect": "read_records",
    },
    {
        "name": "business_snapshot",
        "endpoint": "/agentic/v1/business_snapshot",
        "method": "GET|POST",
        "risk": "low",
        "effect": "read_business_summary",
    },
    {
        "name": "business_events",
        "endpoint": "/agentic/v1/business_events",
        "method": "GET|POST",
        "risk": "low",
        "effect": "read_normalized_recent_changes",
    },
    {
        "name": "business_cockpit",
        "endpoint": "/agentic/v1/business_cockpit",
        "method": "GET|POST",
        "risk": "low",
        "effect": "read_executive_business_metrics",
    },
    {
        "name": "action_plan",
        "endpoint": "/agentic/v1/action_plan",
        "method": "POST",
        "risk": "low",
        "effect": "plan_operations_without_execution",
        "executes": False,
    },
    {
        "name": "plan_and_submit",
        "endpoint": "/agentic/v1/plan_and_submit",
        "method": "POST",
        "risk": "medium",
        "effect": "chain_action_plan_module_gap_check_and_approval_request_submission",
        "executes": False,
        "requires_approval": False,
        "notes": (
            "Chains action_plan -> saas_onboarding module gap check -> approval_requests into one call. "
            "Send 'goal' and optional 'candidate_values' (map of exact placeholder strings from the plan, "
            "e.g. {\"<customer name>\": \"Acme Corp\"}, to concrete values). Returns status "
            "'blocked' (missing Odoo modules, see module_gap_check), 'needs_input' (unresolved placeholders "
            "remain — call again with candidate_values), 'not_approval_eligible' (plan is comprehension-only, "
            "no create/write operations to submit), or 'submitted_for_approval' (a durable AHR-... approval "
            "request was created and is ready for operator review). Never writes to business models directly."
        ),
    },
    {
        "name": "execute_plan",
        "endpoint": "/agentic/v1/execute_plan",
        "method": "POST",
        "risk": "high",
        "effect": "execute_approved_action_plan_operations",
        "executes": True,
        "requires_approval": True,
    },
    {
        "name": "risk_classification",
        "endpoint": "/agentic/v1/risk_classification",
        "method": "POST",
        "risk": "low",
        "effect": "classify_destructive_or_financial_operations_without_execution",
        "executes": False,
    },
    {
        "name": "approval_requests",
        "endpoint": "/agentic/v1/approval_requests",
        "method": "GET|POST",
        "risk": "medium",
        "effect": "create_or_list_durable_agent_action_approval_requests",
        "executes": False,
        "requires_approval": False,
    },
    {
        "name": "okf_bundle",
        "endpoint": "/agentic/v1/okf_bundle",
        "method": "GET|POST",
        "risk": "low",
        "effect": "export_agent_readable_okf_markdown_bundle",
        "executes": False,
    },
    {
        "name": "audit_logs",
        "endpoint": "/agentic/v1/audit_logs",
        "method": "GET|POST",
        "risk": "low",
        "effect": "review_filtered_agentic_api_audit_trail",
        "executes": False,
    },
    {
        "name": "audit_query",
        "endpoint": "/agentic/v1/audit_query",
        "method": "POST",
        "risk": "low",
        "effect": "query_audit_trail_with_natural_language",
        "executes": False,
    },
    {
        "name": "events_stream",
        "endpoint": "/agentic/v1/events/stream",
        "method": "GET",
        "risk": "low",
        "effect": "stream_real_time_business_events_as_sse",
        "executes": False,
        "notes": "Server-Sent Events endpoint. Polls Odoo for new activity and pushes changes to connected clients. Short-lived (max ~60s); clients should reconnect using the Last-Event-ID header carrying the last received timestamp.",
    },
    {
        "name": "permission_profiles",
        "endpoint": "/agentic/v1/permission_profiles",
        "method": "GET|POST",
        "risk": "low",
        "effect": "describe_role_based_permission_profiles_and_active_profile",
        "executes": False,
    },
    {
        "name": "agent_context",
        "endpoint": "/agentic/v1/agent_context",
        "method": "GET|POST",
        "risk": "low",
        "effect": "return_session_priming_bundle_capabilities_snapshot_approvals_events",
        "executes": False,
        "notes": "Single-call session handshake for agent loops. Returns capabilities summary, record counts by domain, pending approvals, and the 10 most recent business events from the last 3 days. Replaces 3-4 sequential comprehension calls at session start.",
    },
    {
        "name": "agent_digest",
        "endpoint": "/agentic/v1/agent_digest",
        "method": "GET|POST",
        "risk": "low",
        "effect": "return_narrative_business_digest_with_ranked_alerts_and_recommended_actions",
        "executes": False,
        "notes": "Morning-briefing digest: synthesizes cockpit metrics, ranked alerts (critical/warning/info), and recommended next actions into a narrative-ready payload. Returns a headline and briefing text the agent can relay directly to a human. Accepts 'period' param: today|week|month.",
    },
    {
        "name": "nl_search",
        "endpoint": "/agentic/v1/nl_search",
        "method": "POST",
        "risk": "low",
        "effect": "find_odoo_records_using_natural_language_without_knowing_model_names",
        "executes": False,
        "notes": "Natural-language record search. Send 'query' like 'overdue invoices for TechCorp' or 'pending purchase orders this week' — the endpoint resolves the Odoo model, builds a domain, and returns matching records. No LLM required; rule-based entity/status/time/amount extraction. 8 entity types: invoices, sale orders, purchase orders, CRM opportunities, deliveries, customers, vendors, products, employees.",
    },
    {
        "name": "entity_summary",
        "endpoint": "/agentic/v1/entity_summary",
        "method": "POST",
        "risk": "low",
        "effect": "read_single_record_with_key_fields_related_counts_and_action_hints",
        "executes": False,
        "notes": "Deep-dive summary for a single Odoo record. Pass 'model' (e.g. 'sale.order', or alias like 'invoice') and 'id' (integer). Returns all key fields, counts of related records (order lines, deliveries, invoices, etc.), and recommended next-step actions. Complements nl_search (find many) with inspect (detail one). Accepts 9 entity aliases: invoice/bill, sale_order, purchase_order, opportunity/lead, delivery/shipment, customer/vendor/partner, product, employee.",
    },
    {
        "name": "entity_timeline",
        "endpoint": "/agentic/v1/entity_timeline",
        "method": "POST",
        "risk": "low",
        "effect": "read_api_audit_history_for_a_single_record",
        "executes": False,
        "notes": "Ordered API-layer event history for a single Odoo record. Pass 'model' (or alias) and 'id'. Returns agentic.request.log entries that reference this record, ordered newest-first. Completes the entity inspection story: nl_search (find) → entity_summary (state now) → entity_timeline (what changed and when). Optional params: 'limit' (default 20, max 100), 'since'/'until' ISO-8601 timestamps, 'include_payloads' bool.",
    },
    {
        "name": "batch_entity_summary",
        "endpoint": "/agentic/v1/batch_entity_summary",
        "method": "POST",
        "risk": "low",
        "effect": "read_multiple_records_with_key_fields_related_counts_and_action_hints",
        "executes": False,
        "notes": "Bulk version of entity_summary. Pass 'entities': list of {model, id} objects (up to 20). Optional 'fields' list adds extra fields to every record. Returns results array with one entry per input; each entry is either a full entity_summary (ok=true) or an error object (ok=false). Eliminates the need for N serial entity_summary calls after nl_search returns multiple records.",
    },
    {
        "name": "context_primer",
        "endpoint": "/agentic/v1/context_primer",
        "method": "GET|POST",
        "risk": "low",
        "effect": "return_full_session_primer_combining_context_digest_and_top_approval_details",
        "executes": False,
        "notes": (
            "Ultra-fast session handshake in one call. "
            "Combines agent_context (capabilities + snapshot + events), "
            "agent_digest (alerts + recommendations + narrative headline), and "
            "top pending approvals with their full operations plus entity summaries "
            "for the records those operations target. "
            "Replaces 5+ sequential calls at session start. "
            "Optional params: 'since' (ISO-8601 event cursor), "
            "'period' (today/week/month for digest), "
            "'max_approvals' (default 3, max 5)."
        ),
    },
    {
        "name": "watchlist",
        "endpoint": "/agentic/v1/watchlist",
        "method": "POST",
        "risk": "low",
        "effect": "subscribe_or_check_record_change_notifications",
        "executes": False,
        "notes": (
            "Agent watchlist for persistent record-change subscriptions. "
            "Actions: 'subscribe' (model+id, optional label/fields), "
            "'unsubscribe' (watch_id), 'list' (all active watches), "
            "'check' (poll all active watches for write_date changes since last check; "
            "updates last_checked_at and returns hits). "
            "Low risk — writes only to agentic.watchlist, not to business records."
        ),
    },
    {
        "name": "diff_summary",
        "endpoint": "/agentic/v1/diff_summary",
        "method": "GET|POST",
        "risk": "low",
        "effect": "compare_two_historical_business_snapshots_and_return_structured_narrative_diff",
        "executes": False,
        "notes": (
            "Compares two recorded business_snapshot audit logs and returns which ERP domain "
            "counts changed, net delta, module install/removal diff, and a narrative summary. "
            "Defaults to the two most recent successful snapshots. Optional params: "
            "'to_id' (agentic.request.log id, default latest), 'from_id' (default second-latest), "
            "'from_days_ago' (pick the closest snapshot at/before now-N days instead of from_id). "
            "Requires at least two recorded business_snapshot calls to compare."
        ),
    },
    {
        "name": "saas_onboarding",
        "endpoint": "/agentic/v1/saas_onboarding",
        "method": "POST",
        "risk": "low",
        "effect": "recommend_odoo_module_configuration_from_natural_language_intent",
        "executes": False,
        "notes": (
            "Maps a free-text description of what a customer/business needs ('intent') to a "
            "recommended set of Odoo modules from a fixed catalog (Sales, Purchasing, Inventory, "
            "Accounting, CRM, Projects, HR, Manufacturing), each with matched keywords and a "
            "confidence score. Cross-references against currently installed modules to separate "
            "recommendations already covered from gaps. Pure text matching, no LLM dependency, "
            "no side effects — does not install or change anything."
        ),
    },
    {
        "name": "multi_company_readiness",
        "endpoint": "/agentic/v1/multi_company_readiness",
        "method": "GET|POST",
        "risk": "low",
        "effect": "read_multi_company_diagnostic",
        "executes": False,
        "notes": (
            "Reports every res.company record, whether more than one is active, which tracked ERP "
            "models carry a company_id field, and flags the current gap: all comprehension/read "
            "endpoints query via sudo() without a company_id filter, so multi-company installs get "
            "cross-company data in every response. Read-only diagnostic, no side effects."
        ),
    },
    {
        "name": "switch_company",
        "endpoint": "/agentic/v1/switch_company",
        "method": "POST",
        "risk": "low",
        "effect": "mint_short_lived_company_scope_cursor",
        "executes": False,
        "notes": (
            "Closes the 'session-level company switching' gap multi_company_readiness used to name: "
            "send 'company_id' (or 'all_companies': true) and get back an opaque 'cursor' string, valid "
            "for AGENTIC_HEADLESS_COMPANY_CURSOR_TTL_SECONDS (default 900s) and bound to the bearer token "
            "that requested it. Validates the target company against AGENTIC_HEADLESS_COMPANY_ALLOWLIST "
            "the same way resolve_company_scope does, so the cursor can never grant more than an explicit "
            "company_id would. Echo the cursor back as 'company_cursor' in the JSON body of any endpoint "
            "listed in multi_company_readiness's read_endpoints_company_scoped, instead of repeating "
            "company_id on every call. No side effects — mints a signed value, writes nothing."
        ),
    },
    {
        "name": "create",
        "endpoint": "/agentic/v1/create",
        "method": "POST",
        "risk": "medium",
        "effect": "create_record",
        "requires_approval": False,
    },
    {
        "name": "write",
        "endpoint": "/agentic/v1/write",
        "method": "POST",
        "risk": "medium",
        "effect": "update_records",
        "requires_approval": False,
    },
    {
        "name": "call",
        "endpoint": "/agentic/v1/call",
        "method": "POST",
        "risk": "high",
        "effect": "invoke_model_method",
        "requires_approval": True,
    },
    {
        "name": "module_install",
        "endpoint": "/agentic/v1/module_install",
        "method": "POST",
        "risk": "high",
        "effect": "install_odoo_modules_via_ir_module_module",
        "executes": False,
        "requires_approval": True,
        "admin_only": True,
        "notes": (
            "Send 'modules' (list of technical module names, e.g. from saas_onboarding's install_order). "
            "Without a valid approved 'approval_reference', creates a durable AHR-... approval request and "
            "returns status 'submitted_for_approval'. Once approved, call again with the same modules, "
            "approved=true, and the approval_reference. Execution itself only runs when the server operator "
            "has set AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1 (disabled by default); otherwise returns "
            "'approved_execution_disabled' so the approval stays valid for a human to finish via the Odoo "
            "Apps menu. Module installs change the shared database for every user and are not cleanly "
            "reversible, so this stays admin-profile-only and off by default. Pass 'async': true on the "
            "approved execution call to schedule the install as a one-shot ir.cron job instead of running "
            "button_immediate_install() inline in the HTTP request (returns 'install_scheduled'); recommended "
            "since the install commits the transaction and reloads the Odoo registry. Pass 'dry_run': true "
            "on the approved execution call to validate the approval reference and preview exactly which "
            "modules would be installed (status 'dry_run', no module state change, approval stays "
            "'approved') without requiring AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL or touching ir.cron -- "
            "useful for verifying the approval/execution-gating plumbing end-to-end against a real server "
            "without ever mutating the shared database's installed modules."
        ),
    },
    {
        "name": "module_install_status",
        "endpoint": "/agentic/v1/module_install_status",
        "method": "GET or POST",
        "risk": "low",
        "effect": "read_only",
        "executes": False,
        "requires_approval": False,
        "notes": (
            "Send 'approval_reference' (an AHR-... reference from module_install). Returns the approval "
            "request's current status plus, when module_install was called with async=true, the scheduled "
            "ir.cron job's own active/failure_count/first_failure_date — so a caller can tell 'still "
            "running', 'succeeded (consumed)', or 'failed and retrying/deactivated' without guessing from "
            "silence or polling entity_summary on ir.module.module."
        ),
    },
    {
        "name": "prune_audit_logs",
        "endpoint": "/agentic/v1/prune_audit_logs",
        "method": "POST",
        "risk": "high",
        "effect": "delete_agentic_request_log_rows",
        "executes": False,
        "requires_approval": True,
        "admin_only": True,
        "notes": (
            "Enforces the retention_policy.expired_count diagnostic already surfaced by audit_logs/"
            "audit_query (AUDIT_LOG_RETENTION_DAYS, default 90) by actually deleting agentic.request.log "
            "rows older than 'retention_days' (optional override, default AUDIT_LOG_RETENTION_DAYS, "
            "clamped 7-3650). Without a valid approved 'approval_reference', creates a durable AHR-... "
            "approval request with expired_count and a sample of the oldest matching rows for operator "
            "review, and returns status 'submitted_for_approval'. Once approved, call again with the same "
            "retention_days, approved=true, and the approval_reference to execute the deletion; the cutoff "
            "timestamp is recomputed from retention_days at execution time (not frozen at submission time), "
            "so approving later still deletes everything currently older than the window. Deletion is "
            "permanent (no soft-delete/active field on agentic.request.log) and admin-profile-only."
        ),
    },
]

RISKY_OPERATIONS = [
    {
        "name": "call",
        "reason": "Arbitrary public model methods can trigger workflows, posting, confirmations, or integrations.",
        "current_guardrail": "Private methods are blocked. Durable approval requests exist; call execution remains blocked from execute_plan.",
    },
    {
        "name": "module_install",
        "reason": "Installing an Odoo module changes the shared database schema/feature set for every user and cannot be cleanly reversed by uninstalling.",
        "current_guardrail": "Admin-profile-only, requires a durable approved AHR-... approval reference, and execution is disabled unless the operator sets AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1.",
    },
    {
        "name": "prune_audit_logs",
        "reason": "Deleting agentic.request.log rows permanently destroys the agent's own audit trail; there is no undo.",
        "current_guardrail": "Admin-profile-only, requires a durable approved AHR-... approval reference (with an operator-reviewable sample of the rows to be deleted), and only deletes rows older than the approved retention_days window.",
    },
    {
        "name": "write_financial_records",
        "reason": "Financial records can affect invoices, journals, tax reports, and external accounting state.",
        "current_guardrail": "risk_classification flags account.move create/write as high risk and execute_plan blocks account.move writes outright.",
    },
    {
        "name": "confirm_or_cancel_documents",
        "reason": "State-changing workflow methods can commit sales, purchase, stock, manufacturing, or accounting actions.",
        "current_guardrail": "Treat state transitions as approval-required and create an approval request before an adapter executes them.",
    },
]

# Risk classification policy (AH-0105). Centralizes how destructive or
# financial operations are scored before any execution path runs.
FINANCIAL_MODELS = {
    "account.move",
    "account.move.line",
    "account.payment",
    "account.payment.register",
    "account.bank.statement",
    "account.bank.statement.line",
    "account.journal",
    "account.account",
    "account.tax",
    "account.reconcile.model",
    "account.full.reconcile",
    "account.partial.reconcile",
}
DESTRUCTIVE_OPERATIONS = {"unlink", "delete", "remove"}
ARBITRARY_OPERATIONS = {"call"}
WRITE_OPERATIONS = {"create", "write", "update"}
READ_ONLY_OPERATIONS = {
    "search_read",
    "read",
    "search",
    "search_count",
    "name_search",
    "schema",
    "fields_get",
    # Comprehension endpoints surface aggregated business context without
    # mutating any record, so action plans built from them stay low risk.
    "business_snapshot",
    "business_events",
    "business_cockpit",
    "capabilities",
    "events_stream",
    "agent_context",
    "agent_digest",
    "nl_search",
    "entity_summary",
    "entity_timeline",
    "batch_entity_summary",
    "context_primer",
    # watchlist writes only to agentic.watchlist (agent-internal), not business records
    "watchlist",
    "diff_summary",
    "saas_onboarding",
    # switch_company mints a signed cursor string; it reads/writes no business record
    "switch_company",
}
STATE_SENSITIVE_FIELDS = {
    "state",
    "active",
    "payment_state",
    "move_type",
    "amount_total",
    "amount_residual",
    "reconciled",
    "posted",
    "company_id",
    "currency_id",
}
RISK_LEVEL_ORDER = {"low": 0, "medium": 1, "high": 2}

# Permission profiles (AH-0104). Defense in depth on top of the bearer token:
# even a valid API key is scoped to one role so an agent can only run the
# operations its role permits. The active profile is selected per request via
# the `X-Agentic-Profile` header, or globally via AGENTIC_HEADLESS_PROFILE.
# When neither is set the API stays fully open as `admin` for backward compat.
READ_PLAN_OPERATION_NAMES = {
    "health",
    "schema",
    "search_read",
    "business_snapshot",
    "business_events",
    "business_cockpit",
    "capabilities",
    "action_plan",
    "plan_and_submit",
    "risk_classification",
    "okf_bundle",
    "audit_logs",
    "audit_query",
    "events_stream",
    "approval_requests",
    "permission_profiles",
    "agent_context",
    "agent_digest",
    "nl_search",
    "entity_summary",
    "entity_timeline",
    "batch_entity_summary",
    "context_primer",
    "watchlist",
    "diff_summary",
    "saas_onboarding",
    "multi_company_readiness",
    "switch_company",
}
PERMISSION_PROFILES = {
    "executive": {
        "label": "Executive (read-only)",
        "description": "Business comprehension, planning, audit review, and approval requests. Cannot write, call methods, or execute plans.",
        "operations": set(READ_PLAN_OPERATION_NAMES),
        "allow_financial": False,
    },
    "ops": {
        "label": "Operations operator",
        "description": "Everything an executive can do plus create/write/execute_plan on non-financial models. Cannot touch accounting models or invoke arbitrary methods.",
        "operations": READ_PLAN_OPERATION_NAMES | {"create", "write", "execute_plan"},
        "allow_financial": False,
    },
    "finance": {
        "label": "Finance operator",
        "description": "Everything an ops operator can do plus create/write/execute_plan on financial/accounting models. Cannot invoke arbitrary methods.",
        "operations": READ_PLAN_OPERATION_NAMES | {"create", "write", "execute_plan"},
        "allow_financial": True,
    },
    "admin": {
        "label": "Administrator",
        "description": "Unrestricted access to every agentic operation including arbitrary model method calls.",
        "operations": "*",
        "allow_financial": True,
    },
}
DEFAULT_PROFILE = "admin"

ERP_MODEL_CATALOG = [
    ("res.partner", "contacts", ["name", "email", "phone", "is_company"]),
    ("res.company", "companies", ["name", "email", "phone", "currency_id"]),
    ("res.users", "users", ["name", "login", "company_id"]),
    ("crm.lead", "crm_pipeline", ["name", "stage_id", "expected_revenue", "probability"]),
    ("sale.order", "sales", ["name", "partner_id", "state", "amount_total", "date_order"]),
    ("purchase.order", "purchasing", ["name", "partner_id", "state", "amount_total", "date_order"]),
    ("stock.picking", "inventory", ["name", "partner_id", "state", "scheduled_date"]),
    ("account.move", "accounting", ["name", "partner_id", "state", "move_type", "amount_total"]),
    ("project.project", "projects", ["name", "partner_id", "user_id"]),
    ("project.task", "tasks", ["name", "project_id", "stage_id", "user_ids"]),
    ("hr.employee", "people", ["name", "work_email", "department_id", "job_id"]),
    ("mrp.production", "manufacturing", ["name", "product_id", "state", "product_qty"]),
    ("helpdesk.ticket", "support", ["name", "partner_id", "stage_id", "priority"]),
]

BUSINESS_EVENT_MODEL_CATALOG = [
    ("crm.lead", "crm", ["name", "stage_id", "expected_revenue", "probability", "create_date", "write_date", "create_uid", "write_uid"]),
    ("sale.order", "sales", ["name", "partner_id", "state", "amount_total", "date_order", "create_date", "write_date", "create_uid", "write_uid"]),
    ("stock.picking", "inventory", ["name", "partner_id", "state", "scheduled_date", "create_date", "write_date", "create_uid", "write_uid"]),
    ("account.move", "accounting", ["name", "partner_id", "state", "move_type", "amount_total", "create_date", "write_date", "create_uid", "write_uid"]),
    ("project.project", "projects", ["name", "partner_id", "user_id", "create_date", "write_date", "create_uid", "write_uid"]),
    ("project.task", "projects", ["name", "project_id", "stage_id", "user_ids", "create_date", "write_date", "create_uid", "write_uid"]),
]

ACTION_PLAN_TEMPLATES = [
    {
        "intent": "create_crm_lead",
        "title": "Create a CRM opportunity",
        "keywords": ["lead", "opportunity", "crm", "pipeline", "prospect"],
        "required_models": ["crm.lead", "res.partner"],
        "required_inputs": ["lead name or opportunity summary"],
        "optional_inputs": ["customer", "expected revenue", "probability", "salesperson"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "res.partner",
                "purpose": "Find an existing customer/contact before linking the lead.",
                "payload_template": {
                    "model": "res.partner",
                    "domain": [["name", "ilike", "<customer name>"]],
                    "fields": ["name", "email", "phone", "is_company"],
                    "limit": 5,
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "crm.lead",
                "purpose": "Create the opportunity after a human or agent fills confirmed values.",
                "payload_template": {
                    "model": "crm.lead",
                    "values": {
                        "name": "<opportunity summary>",
                        "partner_id": "<res.partner id, optional>",
                        "expected_revenue": "<amount, optional>",
                        "probability": "<0-100, optional>",
                    },
                },
            },
        ],
    },
    {
        "intent": "create_sales_quotation",
        "title": "Create a sales quotation",
        "keywords": ["quote", "quotation", "sales order", "sale order", "proposal", "sell"],
        "required_models": ["sale.order", "res.partner"],
        "required_inputs": ["customer", "order lines or commercial summary"],
        "optional_inputs": ["validity date", "pricelist", "salesperson"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "res.partner",
                "purpose": "Resolve the customer before creating a quotation.",
                "payload_template": {
                    "model": "res.partner",
                    "domain": [["name", "ilike", "<customer name>"]],
                    "fields": ["name", "email", "phone", "is_company"],
                    "limit": 5,
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "sale.order",
                "purpose": "Create a draft quotation. Order lines should be added only after product and pricing lookup.",
                "payload_template": {
                    "model": "sale.order",
                    "values": {
                        "partner_id": "<res.partner id>",
                    },
                },
            },
        ],
    },
    {
        "intent": "create_purchase_order",
        "title": "Create a purchase order",
        "keywords": ["purchase order", "purchase request", "buy from vendor", "procure", "procurement", "vendor order", "restock from supplier"],
        "required_models": ["purchase.order", "res.partner"],
        "required_inputs": ["vendor", "products or order lines"],
        "optional_inputs": ["expected delivery date", "payment terms"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "res.partner",
                "purpose": "Resolve the vendor before creating a purchase order.",
                "payload_template": {
                    "model": "res.partner",
                    "domain": [["name", "ilike", "<vendor name>"], ["supplier_rank", ">", 0]],
                    "fields": ["name", "email", "phone", "is_company"],
                    "limit": 5,
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "purchase.order",
                "purpose": "Create a draft purchase order. Order lines should be added only after product and vendor pricing lookup.",
                "payload_template": {
                    "model": "purchase.order",
                    "values": {
                        "partner_id": "<res.partner id>",
                    },
                },
            },
        ],
    },
    {
        "intent": "review_financial_documents",
        "title": "Review invoices or accounting moves",
        "keywords": ["invoice", "bill", "accounting", "payment", "overdue", "cash", "receivable", "payable"],
        "required_models": ["account.move"],
        "required_inputs": [],
        "optional_inputs": ["customer/vendor", "date range", "state", "move type"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "account.move",
                "purpose": "Inspect financial documents before proposing any state-changing action.",
                "payload_template": {
                    "model": "account.move",
                    "domain": [["move_type", "in", ["out_invoice", "in_invoice"]]],
                    "fields": ["name", "partner_id", "state", "move_type", "amount_total"],
                    "limit": 20,
                    "order": "date desc",
                },
            },
        ],
        "risk": "high",
        "approval_required": True,
    },
    {
        "intent": "review_inventory_deliveries",
        "title": "Review delivery or inventory work",
        "keywords": ["inventory", "stock", "delivery", "picking", "warehouse", "shipment", "ship"],
        "required_models": ["stock.picking"],
        "required_inputs": [],
        "optional_inputs": ["customer/vendor", "scheduled date", "state"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "stock.picking",
                "purpose": "Inspect transfers before proposing confirmations, cancellations, or scheduling changes.",
                "payload_template": {
                    "model": "stock.picking",
                    "domain": [],
                    "fields": ["name", "partner_id", "state", "scheduled_date"],
                    "limit": 20,
                    "order": "scheduled_date asc",
                },
            },
        ],
        "risk": "medium",
        "approval_required": True,
    },
    {
        "intent": "review_business_activity",
        "title": "Understand recent business activity",
        "keywords": ["what changed", "recent", "activity", "summary", "status", "snapshot", "business"],
        "required_models": [],
        "required_inputs": [],
        "optional_inputs": ["time window"],
        "operations": [
            {
                "operation": "business_snapshot",
                "endpoint": "/agentic/v1/business_snapshot",
                "model": None,
                "purpose": "Read current ERP surface, counts, samples, and trend memory.",
                "payload_template": {
                    "sample_limit": 3,
                },
            },
            {
                "operation": "business_events",
                "endpoint": "/agentic/v1/business_events",
                "model": None,
                "purpose": "Read normalized recent operational changes.",
                "payload_template": {
                    "since_days": 7,
                    "limit": 50,
                },
            },
        ],
    },
    {
        "intent": "plan_manufacturing_order",
        "title": "Plan a manufacturing/production order",
        "keywords": ["manufacture", "manufacturing", "production order", "bill of materials", "bom", "build", "assemble", "mrp"],
        "required_models": ["mrp.production"],
        "required_inputs": ["product to manufacture", "quantity"],
        "optional_inputs": ["bill of materials", "scheduled date", "work center"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "mrp.production",
                "purpose": "Inspect existing manufacturing orders before proposing a new one.",
                "payload_template": {
                    "model": "mrp.production",
                    "domain": [],
                    "fields": ["name", "product_id", "state", "product_qty"],
                    "limit": 20,
                    "order": "date_start desc",
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "mrp.production",
                "purpose": "Create a draft manufacturing order after product and quantity are confirmed.",
                "payload_template": {
                    "model": "mrp.production",
                    "values": {
                        "product_id": "<product.product id>",
                        "product_qty": "<quantity>",
                    },
                },
            },
        ],
        "risk": "medium",
        "approval_required": True,
    },
    {
        "intent": "create_project_task",
        "title": "Create a project task",
        "keywords": ["project task", "task", "project", "milestone", "deliverable", "assign work"],
        "required_models": ["project.task", "project.project"],
        "required_inputs": ["task name or summary", "project"],
        "optional_inputs": ["assignee", "deadline", "stage", "description"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "project.project",
                "purpose": "Resolve the target project before creating the task.",
                "payload_template": {
                    "model": "project.project",
                    "domain": [["name", "ilike", "<project name>"]],
                    "fields": ["name", "user_id"],
                    "limit": 5,
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "project.task",
                "purpose": "Create a draft task after project and summary are confirmed.",
                "payload_template": {
                    "model": "project.task",
                    "values": {
                        "name": "<task name or summary>",
                        "project_id": "<project.project id>",
                        "user_ids": "<assignee res.users id, optional>",
                        "date_deadline": "<deadline, optional>",
                    },
                },
            },
        ],
    },
    {
        "intent": "onboard_employee",
        "title": "Onboard a new employee",
        "keywords": ["hire", "onboard", "onboarding", "new employee", "new hire", "recruit", "staff member"],
        "required_models": ["hr.employee"],
        "required_inputs": ["employee name", "job position"],
        "optional_inputs": ["department", "manager", "work email", "start date"],
        "operations": [
            {
                "operation": "search_read",
                "endpoint": "/agentic/v1/search_read",
                "model": "hr.department",
                "purpose": "Resolve the target department before creating the employee record.",
                "payload_template": {
                    "model": "hr.department",
                    "domain": [["name", "ilike", "<department name>"]],
                    "fields": ["name", "manager_id"],
                    "limit": 5,
                },
            },
            {
                "operation": "create",
                "endpoint": "/agentic/v1/create",
                "model": "hr.employee",
                "purpose": "Create a draft employee record after name, position, and department are confirmed.",
                "payload_template": {
                    "model": "hr.employee",
                    "values": {
                        "name": "<employee name>",
                        "job_title": "<job position>",
                        "department_id": "<hr.department id, optional>",
                        "work_email": "<work email, optional>",
                    },
                },
            },
        ],
        "risk": "medium",
        "approval_required": True,
    },
]


class AgenticHeadlessController(http.Controller):
    @http.route(
        "/agentic/ui/approvals",
        type="http",
        auth="user",
        methods=["GET"],
    )
    def mobile_approvals(self, **_kwargs):
        approval_reference = required_string(request.params, "approval_reference")
        notice = required_string(request.params, "notice")
        error = required_string(request.params, "error")
        domain = []
        if approval_reference:
            domain.append(("approval_reference", "=", approval_reference))
        records = request.env["agentic.approval.request"].sudo().search(
            domain,
            order="create_date desc, id desc",
            limit=20,
        )
        return html_response(render_mobile_approvals(records, notice=notice, error=error))

    @http.route(
        "/agentic/ui/approvals/demo",
        type="http",
        auth="user",
        methods=["POST"],
        csrf=False,
    )
    def mobile_create_demo_approval(self, **_kwargs):
        if not approval_queue_available():
            return redirect_mobile_approvals(error="Approval queue is not installed yet.")

        operation = demo_write_operation()
        normalized, validation_error = normalize_execution_operations([operation])
        if validation_error:
            return redirect_mobile_approvals(error="Demo operation could not be normalized.")

        goal = "Escalate Glob.ai demo customer follow-up"
        plan = {
            "title": goal,
            "operations": [operation],
            "demo_story": "Agent proposes a customer-risk write. Odoo requires operator approval before execution.",
        }
        record = request.env["agentic.approval.request"].sudo().create({
            "name": goal,
            "goal": goal,
            "requested_by": request.env.user.display_name,
            "risk": infer_operations_risk(normalized),
            "plan_json": json.dumps(plan, indent=2, default=str),
            "normalized_operations_json": json.dumps(normalized, indent=2, default=str),
            "approval_note": "Mobile demo request generated from /agentic/ui/approvals.",
        })
        return redirect_mobile_approvals(
            approval_reference=record.approval_reference,
            notice=f"Created {record.approval_reference}. Review and approve it before execution.",
        )

    @http.route(
        "/agentic/ui/approvals/<int:approval_id>/approve",
        type="http",
        auth="user",
        methods=["POST"],
        csrf=False,
    )
    def mobile_approve_approval(self, approval_id, **_kwargs):
        record = request.env["agentic.approval.request"].sudo().browse(approval_id).exists()
        if not record:
            return redirect_mobile_approvals(error="Approval request not found.")
        if record.status != "pending":
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error=f"{record.approval_reference} is {record.status}.")
        record.action_approve()
        return redirect_mobile_approvals(approval_reference=record.approval_reference, notice=f"Approved {record.approval_reference}.")

    @http.route(
        "/agentic/ui/approvals/<int:approval_id>/reject",
        type="http",
        auth="user",
        methods=["POST"],
        csrf=False,
    )
    def mobile_reject_approval(self, approval_id, **_kwargs):
        record = request.env["agentic.approval.request"].sudo().browse(approval_id).exists()
        if not record:
            return redirect_mobile_approvals(error="Approval request not found.")
        if record.status != "pending":
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error=f"{record.approval_reference} is {record.status}.")
        reason = required_string(request.params, "rejection_reason") or "Rejected from mobile review UI."
        record.write({"rejection_reason": reason})
        record.action_reject()
        return redirect_mobile_approvals(approval_reference=record.approval_reference, notice=f"Rejected {record.approval_reference}.")

    @http.route(
        "/agentic/ui/approvals/<int:approval_id>/execute",
        type="http",
        auth="user",
        methods=["POST"],
        csrf=False,
    )
    def mobile_execute_approval(self, approval_id, **_kwargs):
        record = request.env["agentic.approval.request"].sudo().browse(approval_id).exists()
        if not record:
            return redirect_mobile_approvals(error="Approval request not found.")
        if record.status != "approved":
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error=f"{record.approval_reference} must be approved before execution.")

        operations = parse_logged_json(record.normalized_operations_json)
        if not isinstance(operations, list) or not operations:
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error="Stored approval operations are invalid.")

        validation = validate_approval_reference(record.approval_reference, operations)
        if isinstance(validation, Response):
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error="Approval validation failed.")

        try:
            with request.env.cr.savepoint():
                results = [execute_operation(operation) for operation in operations]
                record.action_mark_consumed()
                log_ui_execution(record, results)
        except ExecutionPlanError as exc:
            return redirect_mobile_approvals(approval_reference=record.approval_reference, error=f"{exc.code}: {exc.message}")

        return redirect_mobile_approvals(approval_reference=record.approval_reference, notice=f"Executed {record.approval_reference}. Audit and rollback details are now available.")

    @http.route(
        "/agentic/v1/health",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        cors="*",
    )
    def health(self, **_kwargs):
        return json_response({
            "ok": True,
            "service": "agentic_headless",
            "database": getattr(request.env.cr, "dbname", None),
        })

    @http.route(
        "/agentic/v1/schema",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def schema(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        model_name = required_string(payload, "model")
        if not model_name:
            return json_error("missing_model", "Expected JSON field 'model'.", 400)

        model = get_model(model_name)
        if isinstance(model, Response):
            return model

        attributes = payload.get("attributes") or [
            "string",
            "type",
            "required",
            "readonly",
            "relation",
            "selection",
            "help",
        ]
        fields = model.fields_get(allfields=payload.get("fields"), attributes=attributes)
        return json_response({
            "ok": True,
            "model": model_name,
            "fields": fields,
        })

    @http.route(
        "/agentic/v1/search_read",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def search_read(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        model = get_model(required_string(payload, "model"))
        if isinstance(model, Response):
            return model

        domain = payload.get("domain") or []
        fields = payload.get("fields")
        limit = bounded_limit(payload.get("limit", 80))
        offset = int(payload.get("offset") or 0)
        order = payload.get("order")

        rows = model.search_read(
            domain=domain,
            fields=fields,
            offset=offset,
            limit=limit,
            order=order,
        )
        return json_response({
            "ok": True,
            "count": len(rows),
            "rows": rows,
        })

    @http.route(
        "/agentic/v1/business_snapshot",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def business_snapshot(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        sample_limit = min(bounded_limit(payload.get("sample_limit", SNAPSHOT_SAMPLE_LIMIT)), 10)
        modules = installed_modules()
        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        surface = [
            model_snapshot(model, domain, fields, sample_limit, company_scope["domain_clause"])
            for model, domain, fields in ERP_MODEL_CATALOG
        ]
        available = [item for item in surface if item["available"]]

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "company": company_snapshot(),
            "company_scope": company_scope["report"],
            "installed_modules": {
                "count": len(modules),
                "names": modules[:80],
            },
            "erp_surface": surface,
            "trend_memory": business_snapshot_trend(surface),
            "insights": business_insights(available, modules),
        })

    @http.route(
        "/agentic/v1/business_events",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def business_events(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        limit = min(bounded_limit(payload.get("limit", 50)), 100)
        since_days = bounded_days(payload.get("since_days", 7))
        since = odoo_fields.Datetime.now() - timedelta(days=since_days)
        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]

        model_results = [
            normalized_model_events(
                model, domain, requested_fields, since, limit, company_scope["domain_clause"]
            )
            for model, domain, requested_fields in BUSINESS_EVENT_MODEL_CATALOG
        ]
        events = sorted(
            [
                event
                for result in model_results
                for event in result["events"]
            ],
            key=lambda event: event["occurred_at"] or "",
            reverse=True,
        )[:limit]

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "window": {
                "since_days": since_days,
                "since": odoo_fields.Datetime.to_string(since),
                "limit": limit,
            },
            "company_scope": company_scope["report"],
            "coverage": [
                {
                    "domain": result["domain"],
                    "model": result["model"],
                    "available": result["available"],
                    "count": result["count"],
                    "company_scoped": result.get("company_scoped", False),
                }
                for result in model_results
            ],
            "count": len(events),
            "events": events,
            "insights": business_event_insights(events, model_results),
        })

    @http.route(
        "/agentic/v1/diff_summary",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def diff_summary(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
            return json_error(
                "audit_log_unavailable",
                "The agentic.request.log model is not installed yet, so no snapshot history exists to diff.",
                503,
            )

        payload = read_json()
        from_id = optional_int(payload.get("from_id"))
        to_id = optional_int(payload.get("to_id"))
        from_days_ago = optional_int(payload.get("from_days_ago"))

        logs = list_successful_business_snapshot_logs(limit=200)
        if not logs:
            return json_error(
                "no_snapshot_history",
                "No successful business_snapshot calls have been recorded yet. "
                "Call business_snapshot at least twice to build diff history.",
                404,
            )

        # AH-0209: unlike the live comprehension endpoints in
        # `COMPANY_SCOPED_READ_ENDPOINTS`, diff_summary intentionally does
        # NOT default-scope to the caller's active company — its whole
        # purpose is comparing arbitrary points in snapshot history, and two
        # existing tests (test_mismatched_company_scope_flagged_in_response)
        # pin that a default call may span companies with the mismatch only
        # flagged as a caveat. `company_id` here is an opt-in restriction:
        # only applied when the caller explicitly asks for it, still
        # validated through the same allowlist/unknown-company checks every
        # other endpoint uses so a restricted API key cannot read another
        # company's snapshot history by passing company_id explicitly.
        #
        # AH-0213: `company_cursor` (minted by /agentic/v1/switch_company)
        # used to be silently ignored here because this check only looked
        # at `company_id` — every other endpoint in
        # `COMPANY_SCOPED_READ_ENDPOINTS` accepts either, but diff_summary's
        # bespoke opt-in gate predates AH-0179's cursor support and was never
        # updated. A caller that minted a cursor for one company and reused
        # it on diff_summary got the unscoped, cross-company default instead
        # of the restriction it asked for.
        company_scope_requested = (
            payload.get("company_id") not in (None, "", False)
            or payload.get("company_cursor") not in (None, "", False)
        )
        scoped_company_id = None
        if company_scope_requested:
            company_scope = resolve_company_scope(payload)
            if company_scope["error"]:
                return company_scope["error"]
            scoped_company_id = company_scope["report"]["company_id"]
            # A cursor minted with all_companies: true resolves to
            # company_id None, which means "no restriction" here too — only
            # filter when a specific company was actually resolved.
            if scoped_company_id is not None:
                logs = [
                    item for item in logs
                    if (item["payload"].get("company_scope") or {}).get("company_id") == scoped_company_id
                ]
                if not logs:
                    return json_error(
                        "no_snapshot_history_for_company",
                        f"No successful business_snapshot logs found scoped to company_id {scoped_company_id}.",
                        404,
                    )

        by_id = {item["id"]: item for item in logs}

        if to_id:
            to_entry = by_id.get(to_id)
            if not to_entry:
                return json_error("to_id_not_found", f"No successful business_snapshot log found with id {to_id}.", 404)
        else:
            to_entry = logs[0]

        if from_id:
            from_entry = by_id.get(from_id)
            if not from_entry:
                return json_error("from_id_not_found", f"No successful business_snapshot log found with id {from_id}.", 404)
        elif from_days_ago is not None:
            target_time = odoo_fields.Datetime.now() - timedelta(days=max(0, from_days_ago))
            candidates = [
                item for item in logs
                if item["id"] != to_entry["id"] and item["create_date"] <= target_time
            ]
            from_entry = candidates[0] if candidates else logs[-1]
        else:
            remaining = [item for item in logs if item["id"] != to_entry["id"]]
            if not remaining:
                return json_error(
                    "insufficient_snapshot_history",
                    "Only one successful business_snapshot exists. Call business_snapshot again later to build diff history.",
                    409,
                )
            from_entry = remaining[0]

        if from_entry["id"] == to_entry["id"]:
            return json_error("identical_snapshots", "from_id and to_id resolve to the same business_snapshot log.", 400)

        from_payload = from_entry["payload"]
        to_payload = to_entry["payload"]
        from_surface = from_payload.get("erp_surface") or []
        to_surface = to_payload.get("erp_surface") or []

        changes, net_delta = diff_surfaces(from_surface, to_surface)
        module_diff = diff_modules(
            (from_payload.get("installed_modules") or {}).get("names") or [],
            (to_payload.get("installed_modules") or {}).get("names") or [],
        )

        from_company_id = (from_payload.get("company_scope") or {}).get("company_id")
        to_company_id = (to_payload.get("company_scope") or {}).get("company_id")
        company_scope_mismatch = (
            from_company_id is not None
            and to_company_id is not None
            and from_company_id != to_company_id
        )

        caveats = [
            "installed_modules diff is limited to the first 80 module names captured per snapshot.",
        ]
        if company_scope_mismatch:
            caveats.append(
                f"from snapshot was scoped to company_id {from_company_id} but to snapshot "
                f"was scoped to company_id {to_company_id}: domain_changes and net_count_delta "
                "mix two different companies' data and are not a reliable comparison."
            )

        return json_response({
            "ok": True,
            "compared": {
                "from": {
                    "request_log_id": from_entry["id"],
                    "captured_at": from_entry["create_date"],
                    "company_id": from_company_id,
                },
                "to": {
                    "request_log_id": to_entry["id"],
                    "captured_at": to_entry["create_date"],
                    "company_id": to_company_id,
                },
            },
            "company_scope_mismatch": company_scope_mismatch,
            "company_filter": {
                "applied": scoped_company_id is not None,
                "company_id": scoped_company_id,
            },
            "changed_domain_count": len(changes),
            "net_count_delta": net_delta,
            "domain_changes": changes,
            "module_changes": module_diff,
            "caveats": caveats,
            "narrative": diff_summary_narrative(
                changes, net_delta, module_diff, from_entry["create_date"], to_entry["create_date"]
            ),
        })

    @http.route(
        "/agentic/v1/saas_onboarding",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def saas_onboarding(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        intent = (payload.get("intent") or "").strip()
        goals = payload.get("goals") or []
        if isinstance(goals, str):
            goals = [goals]
        combined_text = " ".join([intent] + [str(item) for item in goals]).strip()

        if not combined_text:
            return json_error(
                "missing_intent",
                "Provide 'intent' (free text describing what the business needs) and/or 'goals' (a list of short phrases).",
                400,
            )

        current_modules = set(installed_modules())
        matches = match_saas_onboarding_intent(combined_text)

        recommended = []
        for match in matches:
            entry = match["entry"]
            recommended.append({
                "domain": entry["domain"],
                "module": entry["module"],
                "label": entry["label"],
                "already_installed": entry["module"] in current_modules,
                "matched_keywords": match["matched_keywords"],
                "score": match["score"],
            })

        already_installed = [item for item in recommended if item["already_installed"]]
        gaps = [item for item in recommended if not item["already_installed"]]

        gap_modules = [item["module"] for item in gaps]
        install_order = compute_saas_onboarding_install_order(gap_modules)
        gap_set = set(gap_modules)
        for item in gaps:
            deps = SAAS_ONBOARDING_DEPENDENCIES.get(item["module"], [])
            item["depends_on"] = [dep for dep in deps if dep in gap_set]

        return json_response({
            "ok": True,
            "intent": combined_text,
            "recommended_modules": recommended,
            "already_installed": already_installed,
            "gaps": gaps,
            "install_order": install_order,
            "unmatched": not recommended,
            "narrative": saas_onboarding_narrative(
                combined_text, recommended, already_installed, gaps, install_order
            ),
        })

    @http.route(
        "/agentic/v1/module_install",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def module_install(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("module_install")
        if profile_error:
            return profile_error

        if not model_exists("ir.module.module"):
            return json_error("module_registry_unavailable", "ir.module.module is not available.", 503)

        payload = read_json()
        modules = payload.get("modules")
        if isinstance(modules, str):
            modules = [modules]
        if not isinstance(modules, list) or not modules:
            return json_error(
                "missing_modules",
                "Expected a non-empty 'modules' list of Odoo technical module names (e.g. from saas_onboarding).",
                400,
            )
        modules = sorted({str(item).strip() for item in modules if str(item).strip()})
        if not modules:
            return json_error("missing_modules", "Expected a non-empty 'modules' list of Odoo technical module names.", 400)
        if len(modules) > 5:
            return json_error("too_many_modules", "module_install accepts at most 5 modules per request.", 400)

        module_model = request.env["ir.module.module"].sudo()
        found = module_model.search_read([("name", "in", modules)], fields=["name", "state"])
        state_by_name = {item["name"]: item["state"] for item in found}
        missing = [name for name in modules if name not in state_by_name]
        if missing:
            return json_error(
                "unknown_module",
                f"Unknown Odoo module(s): {', '.join(missing)}. Use /agentic/v1/saas_onboarding to discover module names.",
                404,
            )

        already_installed = [name for name in modules if state_by_name[name] == "installed"]
        gap_modules = [name for name in modules if state_by_name[name] != "installed"]

        if not gap_modules:
            return json_response({
                "ok": True,
                "status": "already_installed",
                "modules": modules,
                "already_installed": already_installed,
                "narrative": f"All requested module(s) already installed: {', '.join(already_installed)}.",
            })

        risk_summary = (
            "Installing an Odoo module changes the shared database schema and feature set for every user; "
            "uninstalling afterwards does not cleanly reverse data created while the module was active. "
            "Treated as high risk and gated behind a durable approval."
        )
        synthetic_operations = [{"operation": "module_install", "payload": {"modules": gap_modules}}]

        approved = optional_bool(payload.get("approved"))
        approval_reference = required_string(payload, "approval_reference")

        if approved is not True or not is_durable_approval_reference(approval_reference):
            if not approval_queue_available():
                return json_error(
                    "approval_queue_unavailable",
                    "The approval queue is not installed; cannot gate module installs.",
                    503,
                )
            approval_model = request.env["agentic.approval.request"].sudo()
            record = approval_model.create({
                "name": f"Approval: install module(s) {', '.join(gap_modules)}"[:80],
                "goal": f"Install Odoo module(s): {', '.join(gap_modules)}",
                "risk": "high",
                "requested_by": required_string(payload, "requested_by") or "agentic-api",
                "plan_json": json.dumps({
                    "intent": "module_install",
                    "title": f"Install Odoo module(s): {', '.join(gap_modules)}",
                    "modules": gap_modules,
                    "already_installed": already_installed,
                }, default=str, sort_keys=True),
                "normalized_operations_json": json.dumps(synthetic_operations, default=str, sort_keys=True),
                "approval_note": required_string(payload, "approval_note") or risk_summary,
            })
            return json_response({
                "ok": True,
                "status": "submitted_for_approval",
                "modules": modules,
                "gap_modules": gap_modules,
                "already_installed": already_installed,
                "risk_classification": {"risk": "high", "summary": risk_summary},
                "approval_request": serialize_approval_request(record, include_plan=True),
                "execution_contract": {
                    "confirm_endpoint": "/agentic/v1/module_install",
                    "approval_reference": record.approval_reference,
                    "next_step": (
                        "An Odoo operator must approve this request (backend or /agentic/ui/approvals), then call "
                        "module_install again with the same modules, approved=true, and this approval_reference. "
                        "Actual execution also requires the server operator to set "
                        "AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1; otherwise the approved request stays valid for a "
                        "human to finish installing via the Odoo Apps menu."
                    ),
                },
            }, status=201)

        approval_request = validate_approval_reference(approval_reference, synthetic_operations)
        if isinstance(approval_request, Response):
            return approval_request

        if optional_bool(payload.get("dry_run")):
            return json_response({
                "ok": True,
                "status": "dry_run",
                "modules": modules,
                "gap_modules": gap_modules,
                "already_installed": already_installed,
                "preview": {
                    "would_install": gap_modules,
                    "states_before": {name: state_by_name[name] for name in gap_modules},
                },
                "approval_request": serialize_approval_request(approval_request, include_plan=True),
                "narrative": (
                    f"Approval {approval_request.approval_reference} is approved and this request matches "
                    "it, but dry_run=true was set: module_install validated the approval reference against "
                    "the submitted operations and reports what it would install, without calling "
                    "button_immediate_install(), scheduling an ir.cron job, or checking "
                    "AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL. No module state changed and the approval stays "
                    "'approved' (not consumed). Resubmit without dry_run to actually execute (requires the "
                    "server operator to have set AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1), optionally with "
                    "async=true to schedule it via ir.cron instead of running inline."
                ),
            })

        if not optional_bool(os.getenv("AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL")):
            return json_response({
                "ok": True,
                "status": "approved_execution_disabled",
                "modules": modules,
                "gap_modules": gap_modules,
                "already_installed": already_installed,
                "approval_request": serialize_approval_request(approval_request, include_plan=True),
                "narrative": (
                    f"Approval {approval_request.approval_reference} is approved, but this server has not set "
                    "AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1, so module_install will not execute the install. "
                    "An operator can install the approved module(s) via the Odoo Apps menu, or the server "
                    "operator can enable the env flag and resubmit this same request to execute it here."
                ),
            })

        if optional_bool(payload.get("async")):
            if not model_exists("ir.cron"):
                return json_error("cron_unavailable", "ir.cron is not available; cannot schedule an async install.", 503)
            approval_model_record = request.env["ir.model"].sudo().search(
                [("model", "=", "agentic.approval.request")], limit=1
            )
            if not approval_model_record:
                return json_error("cron_unavailable", "agentic.approval.request is not registered as an ir.model.", 503)
            cron_model = request.env["ir.cron"].sudo()
            cron = cron_model.create({
                "name": f"Agentic module install: {approval_request.approval_reference}",
                "model_id": approval_model_record.id,
                "state": "code",
                "code": "pass",
                "user_id": SUPERUSER_ID,
                "active": True,
                "interval_number": 1,
                "interval_type": "minutes",
                "nextcall": odoo_fields.Datetime.now(),
            })
            # Odoo 19's ir.cron has no numbercall/doall one-shot fields; the job
            # deactivates itself as its last statement so it never re-fires.
            cron.write({
                "code": (
                    f"env['agentic.approval.request'].browse({approval_request.id})"
                    ".action_execute_module_install()\n"
                    f"env['ir.cron'].browse({cron.id}).write({{'active': False}})"
                ),
            })
            approval_request.write({"scheduled_cron_id": cron.id})
            return json_response({
                "ok": True,
                "status": "install_scheduled",
                "modules": modules,
                "gap_modules": gap_modules,
                "already_installed": already_installed,
                "approval_request": serialize_approval_request(approval_request, include_plan=True),
                "scheduled_job": {"cron_id": cron.id, "cron_name": cron.name},
                "narrative": (
                    f"Approval {approval_request.approval_reference} is approved and execution is enabled. "
                    "Rather than running button_immediate_install() inline (it commits the transaction and "
                    "reloads the Odoo registry, which is risky to do inside an HTTP worker on a shared "
                    f"database), install has been scheduled as a one-shot ir.cron job (id={cron.id}) that "
                    "runs within seconds via Odoo's own scheduler. Call module_install_status with this "
                    "approval_reference to poll completion — it reports the cron's own failure_count/"
                    "first_failure_date if the scheduled install raised an exception instead of leaving "
                    "the caller to guess from silence."
                ),
            }, status=202)

        try:
            results = approval_request.action_execute_module_install()
        except UserError as exc:
            return json_error("module_install_failed", str(exc), 500)
        except Exception as exc:  # noqa: BLE001 - surface Odoo module install failures to the caller
            return json_error("module_install_failed", str(exc), 500)

        return json_response({
            "ok": True,
            "status": "installed",
            "modules": modules,
            "already_installed": already_installed,
            "results": results,
            "approval_request": serialize_approval_request(approval_request, include_execution_result=True),
        })

    @http.route(
        "/agentic/v1/module_install_status",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def module_install_status(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not approval_queue_available():
            return json_error("approval_queue_unavailable", "The agentic.approval.request model is not installed yet.", 503)

        payload = read_json()
        approval_reference = required_string(payload, "approval_reference")
        if not approval_reference:
            return json_error(
                "missing_approval_reference",
                "Expected 'approval_reference' (the AHR-... reference returned by module_install).",
                400,
            )

        approval_model = request.env["agentic.approval.request"].sudo()
        record = approval_model.search([("approval_reference", "=", approval_reference)], limit=1)
        if not record:
            return json_error("approval_not_found", f"No approval request found for reference {approval_reference}.", 404)

        cron_payload = None
        cron_record = record.scheduled_cron_id if record.scheduled_cron_id else None
        if cron_record and cron_record.exists():
            cron_payload = {
                "cron_id": cron_record.id,
                "cron_name": cron_record.name,
                "active": cron_record.active,
                "failure_count": cron_record.failure_count,
                "first_failure_date": cron_record.first_failure_date,
                "nextcall": cron_record.nextcall,
            }

        summary, narrative = module_install_status_summary(record, cron_payload)
        return json_response({
            "ok": True,
            "approval_reference": approval_reference,
            "status_summary": summary,
            "approval_request": serialize_approval_request(record, include_execution_result=True),
            "scheduled_job": cron_payload,
            "narrative": narrative,
        })

    @http.route(
        "/agentic/v1/prune_audit_logs",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def prune_audit_logs(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("prune_audit_logs")
        if profile_error:
            return profile_error

        if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
            return json_error("audit_log_unavailable", "The agentic.request.log model is not installed yet.", 503)

        payload = read_json()
        retention_days = bounded_retention_days(payload.get("retention_days"))

        log_model = request.env["agentic.request.log"].sudo()
        cutoff = odoo_fields.Datetime.now() - timedelta(days=retention_days)
        cutoff_string = odoo_fields.Datetime.to_string(cutoff)
        expired_domain = [("create_date", "<", cutoff_string)]
        expired_count = log_model.search_count(expired_domain)

        if expired_count == 0:
            return json_response({
                "ok": True,
                "status": "nothing_to_prune",
                "retention_days": retention_days,
                "cutoff": cutoff_string,
                "expired_count": 0,
                "narrative": f"No agentic.request.log rows are older than {retention_days} day(s); nothing to prune.",
            })

        risk_summary = (
            "Deleting agentic.request.log rows permanently destroys the agent's own audit trail; there is no "
            "undo. Treated as high risk and gated behind a durable approval, admin-profile-only."
        )
        synthetic_operations = [{"operation": "prune_audit_logs", "payload": {"retention_days": retention_days}}]

        approved = optional_bool(payload.get("approved"))
        approval_reference = required_string(payload, "approval_reference")

        if approved is not True or not is_durable_approval_reference(approval_reference):
            if not approval_queue_available():
                return json_error(
                    "approval_queue_unavailable",
                    "The approval queue is not installed; cannot gate audit log pruning.",
                    503,
                )
            sample = log_model.search_read(
                expired_domain,
                fields=["id", "name", "endpoint", "operation", "ok", "create_date"],
                order="create_date asc",
                limit=10,
            )
            approval_model = request.env["agentic.approval.request"].sudo()
            record = approval_model.create({
                "name": f"Approval: prune audit logs older than {retention_days}d"[:80],
                "goal": f"Delete agentic.request.log rows older than {retention_days} day(s) (cutoff {cutoff_string})",
                "risk": "high",
                "requested_by": required_string(payload, "requested_by") or "agentic-api",
                "plan_json": json.dumps({
                    "intent": "prune_audit_logs",
                    "title": f"Prune audit logs older than {retention_days} day(s)",
                    "retention_days": retention_days,
                    "expired_count_at_submission": expired_count,
                    "cutoff_at_submission": cutoff_string,
                }, default=str, sort_keys=True),
                "normalized_operations_json": json.dumps(synthetic_operations, default=str, sort_keys=True),
                "approval_note": required_string(payload, "approval_note") or risk_summary,
            })
            return json_response({
                "ok": True,
                "status": "submitted_for_approval",
                "retention_days": retention_days,
                "cutoff": cutoff_string,
                "expired_count": expired_count,
                "sample": sample,
                "risk_classification": {"risk": "high", "summary": risk_summary},
                "approval_request": serialize_approval_request(record, include_plan=True),
                "execution_contract": {
                    "confirm_endpoint": "/agentic/v1/prune_audit_logs",
                    "approval_reference": record.approval_reference,
                    "next_step": (
                        "An Odoo operator must approve this request (backend or /agentic/ui/approvals), then call "
                        "prune_audit_logs again with the same retention_days, approved=true, and this "
                        "approval_reference. The cutoff is recomputed from retention_days at execution time, so "
                        "rows created between submission and approval that have since aged past the window are "
                        "also deleted."
                    ),
                },
            }, status=201)

        approval_request = validate_approval_reference(approval_reference, synthetic_operations)
        if isinstance(approval_request, Response):
            return approval_request

        deleted_count, cutoff_string_exec = approval_request.action_execute_prune_audit_logs()
        return json_response({
            "ok": True,
            "status": "pruned",
            "retention_days": retention_days,
            "cutoff": cutoff_string_exec,
            "deleted_count": deleted_count,
            "approval_reference": approval_request.approval_reference,
            "narrative": (
                f"Deleted {deleted_count} agentic.request.log row(s) older than {retention_days} day(s) "
                f"(cutoff {cutoff_string_exec}) under approval {approval_request.approval_reference}."
            ),
        })

    @http.route(
        "/agentic/v1/multi_company_readiness",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def multi_company_readiness(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not model_exists("res.company"):
            return json_error("company_model_unavailable", "res.company is not available.", 503)

        companies = request.env["res.company"].sudo().search_read(
            [], fields=["name", "currency_id", "active"]
        )
        active_company = request.env.company.sudo()

        model_checks = [
            company_scope_check(model_name, domain_name)
            for model_name, domain_name, _fields in ERP_MODEL_CATALOG
        ]
        company_scoped_models = [item for item in model_checks if item["has_company_id"]]
        multi_company_active = len(companies) > 1
        allowlist_configured, caller_allowed = company_allowlist_for_request()
        if caller_allowed == "*":
            caller_allowed_report = "*"
        elif caller_allowed is None:
            caller_allowed_report = None
        else:
            caller_allowed_report = sorted(caller_allowed)

        # AH-0177: this diagnostic used to unconditionally claim that no
        # endpoint accepted a company_id filter and that every comprehension
        # read aggregated across all companies. That was true when the check
        # was written (AH-0137-era), but AH-0139/AH-0140/AH-0158 since added
        # `resolve_company_scope()` to all eleven endpoints in
        # `COMPANY_SCOPED_READ_ENDPOINTS`, and AH-0153/AH-0159 added the
        # write-path counterpart (`apply_create_company_default` /
        # `foreign_company_records`). An agent calling this endpoint to
        # decide whether company scoping is safe to rely on was being told
        # the opposite of the truth. Report what is actually true instead.
        gaps = []
        if multi_company_active:
            # AH-0179: `/agentic/v1/switch_company` now closes the "no concept
            # of a caller switching their session's active company" gap this
            # used to name unconditionally — a caller can mint a short-lived
            # company_cursor once and echo it on every scoped call instead of
            # repeating company_id. Nothing to report here anymore; left as a
            # comment (not a gaps.append) as a pointer for the next reader,
            # mirroring how AH-0178 handled the allowlist gap below.
            # AH-0178: AGENTIC_HEADLESS_COMPANY_ALLOWLIST now lets an operator
            # lock a bearer token to a fixed set of company ids (enforced in
            # resolve_company_scope). Only call out the gap while the feature
            # is unconfigured — once in use, report what is actually in force
            # for the token on this request instead of claiming it is absent.
            if not allowlist_configured:
                gaps.append(
                    "No API key currently has a company allowlist configured "
                    "(AGENTIC_HEADLESS_COMPANY_ALLOWLIST is unset), so any key may request any "
                    "company_id or all_companies: true."
                )
        if company_scoped_models:
            gaps.append(
                "Write-path company targeting (create/execute_plan) only supports setting "
                "values['company_id'] explicitly on the record being created; there is no equivalent "
                "of resolve_company_scope's company_id/all_companies convenience for writes, by design "
                "(AH-0159) since it is an authorization boundary rather than a read convenience."
            )

        return json_response({
            "ok": True,
            "companies": {
                "count": len(companies),
                "records": companies,
                "active_company": {"id": active_company.id, "name": active_company.name}
                if active_company
                else None,
            },
            "multi_company_active": multi_company_active,
            "models": {
                "checked_count": len(model_checks),
                "company_scoped_count": len(company_scoped_models),
                "unscoped_count": len(model_checks) - len(company_scoped_models),
                "details": model_checks,
            },
            "read_endpoints_company_scoped": sorted(COMPANY_SCOPED_READ_ENDPOINTS),
            "company_allowlist": {
                "configured": allowlist_configured,
                "caller_allowed_companies": caller_allowed_report,
            },
            "switch_company": {
                "available": True,
                "endpoint": "/agentic/v1/switch_company",
                "cursor_ttl_seconds": COMPANY_CURSOR_TTL_SECONDS,
            },
            "gaps": gaps,
            "narrative": multi_company_readiness_narrative(
                companies, multi_company_active, company_scoped_models, gaps, allowlist_configured
            ),
        })

    @http.route(
        "/agentic/v1/switch_company",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def switch_company(self, **_kwargs):
        """Mint a short-lived company_cursor (AH-0179).

        Lets an agent resolve its company scope once (validated against
        AGENTIC_HEADLESS_COMPANY_ALLOWLIST the same way resolve_company_scope
        validates an explicit company_id) and echo the returned cursor back
        as `company_cursor` on subsequent calls to any endpoint in
        multi_company_readiness's read_endpoints_company_scoped, instead of
        repeating company_id/all_companies on every call.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error
        permission_error = enforce_profile("switch_company")
        if permission_error:
            return permission_error

        payload = read_json()
        all_companies = bool(payload.get("all_companies"))
        raw_company_id = payload.get("company_id")

        if not all_companies and raw_company_id in (None, "", False):
            return json_error(
                "missing_company_id",
                "Send 'company_id' (positive integer) or 'all_companies': true.",
                400,
            )

        token = request_bearer_token()
        allowlist_configured, caller_allowed = company_allowlist_for_request()
        company_id = None
        company_name = None

        if all_companies:
            if caller_allowed is not None and caller_allowed != "*":
                return json_error(
                    "company_not_allowed",
                    "This API key's company allowlist does not permit all_companies: true.",
                    403,
                )
        else:
            company_id = optional_int(raw_company_id)
            if company_id is None or company_id <= 0:
                return json_error(
                    "invalid_company_id",
                    f"company_id must be a positive integer, got {raw_company_id!r}.",
                    400,
                )
            if not model_exists("res.company"):
                return json_error("company_model_unavailable", "res.company is not available.", 503)
            company = request.env["res.company"].sudo().browse(company_id)
            if not company.exists():
                return json_error(
                    "unknown_company", f"No res.company record with id {company_id} exists.", 404
                )
            if caller_allowed is not None and caller_allowed != "*" and company_id not in caller_allowed:
                return json_error(
                    "company_not_allowed",
                    f"This API key's company allowlist does not permit company_id {company_id}.",
                    403,
                )
            company_name = company.name

        ttl_seconds = COMPANY_CURSOR_TTL_SECONDS
        cursor = mint_company_cursor(company_id, all_companies, token, ttl_seconds)
        expires_at = int(time.time()) + ttl_seconds

        return json_response({
            "ok": True,
            "cursor": cursor,
            "company_id": company_id,
            "all_companies": all_companies,
            "company_name": company_name,
            "ttl_seconds": ttl_seconds,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
            "allowlist_configured": allowlist_configured,
            "usage": (
                "Echo this value back as 'company_cursor' in the JSON body of any endpoint listed in "
                "multi_company_readiness's read_endpoints_company_scoped, instead of repeating company_id "
                "on every call. Only valid for the bearer token that requested it, and expires after "
                "ttl_seconds."
            ),
        })

    @http.route(
        "/agentic/v1/business_cockpit",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def business_cockpit(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        limit = min(bounded_limit(payload.get("limit", 20)), 50)
        currency = company_currency_name()
        scope = resolve_company_scope(payload)
        if scope["error"]:
            return scope["error"]
        company_domain_clause = scope["domain_clause"]
        cockpit = {
            "revenue": cockpit_revenue(limit, currency, company_domain_clause),
            "pipeline": cockpit_pipeline(limit, currency, company_domain_clause),
            "cash": cockpit_cash(limit, currency, company_domain_clause),
            "inventory_risk": cockpit_inventory_risk(limit, company_domain_clause),
            "delivery_risk": cockpit_delivery_risk(limit, company_domain_clause),
            "approvals": cockpit_approvals(limit),
        }
        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "company": company_snapshot(),
            "company_scope": scope["report"],
            "as_of": odoo_fields.Datetime.to_string(odoo_fields.Datetime.now()),
            "limit": limit,
            "cockpit": cockpit,
            "insights": business_cockpit_insights(cockpit),
        })

    @http.route(
        "/agentic/v1/capabilities",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def capabilities(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        modules = installed_modules()
        domains = [domain_capability(model, domain, fields) for model, domain, fields in ERP_MODEL_CATALOG]
        available_domains = [domain for domain in domains if domain["available"]]

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "service": {
                "name": "agentic_headless",
                "version": addon_version(),
                "api_version": "v1",
            },
            "installed_modules": {
                "count": len(modules),
                "names": modules[:120],
            },
            "models": {
                "tracked_count": len(domains),
                "available_count": len(available_domains),
                "domains": domains,
            },
            "allowed_operations": ALLOWED_OPERATIONS,
            "risky_operations": RISKY_OPERATIONS,
            "guardrails": {
                "authentication": "Bearer token — key-bound profile" if parse_api_key_map() else "Bearer token via AGENTIC_HEADLESS_API_KEY",
                "key_bound_profiles": bool(parse_api_key_map()),
                "private_methods_blocked": True,
                "max_search_read_limit": MAX_LIMIT,
                "audit_log_model": model_exists("agentic.request.log"),
                "audit_log_query_filters": True,
                "audit_log_retention_days": AUDIT_LOG_RETENTION_DAYS,
                "approved_plan_execution": True,
                "approval_queue": approval_queue_available(),
                "risk_classifier": True,
                "permission_profiles": True,
            },
            "permission_profiles": {
                "active_profile": active_profile_name(),
                "default_profile": DEFAULT_PROFILE,
                "available": sorted(PERMISSION_PROFILES),
                "mode": "key_bound" if parse_api_key_map() else "header",
                "selection_header": "X-Agentic-Profile (ignored in key-bound mode)" if parse_api_key_map() else "X-Agentic-Profile",
                "endpoint": "/agentic/v1/permission_profiles",
            },
            "next_safety_gaps": [],
        })

    @http.route(
        "/agentic/v1/permission_profiles",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def permission_profiles(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        name, profile, error = resolve_active_profile()
        if error:
            return error

        key_bound = bool(parse_api_key_map())
        return json_response({
            "ok": True,
            "active_profile": {
                "name": name,
                "label": profile["label"],
                "description": profile["description"],
                "allowed_operations": "*" if profile["operations"] == "*" else sorted(profile["operations"]),
                "allow_financial": profile["allow_financial"],
            },
            "default_profile": DEFAULT_PROFILE,
            "mode": "key_bound" if key_bound else "header",
            "selection": {
                "key_bound_mode": key_bound,
                "header": "X-Agentic-Profile (ignored — profile locked to API key)" if key_bound else "X-Agentic-Profile",
                "env": "AGENTIC_HEADLESS_PROFILE (ignored — profile locked to API key)" if key_bound else "AGENTIC_HEADLESS_PROFILE",
                "precedence": "Profile locked to the API key presented (AGENTIC_HEADLESS_API_KEYS)." if key_bound else "Request header overrides env var; unset falls back to the default profile.",
                "key_format": "AGENTIC_HEADLESS_API_KEYS=key1:executive,key2:ops,key3:finance,key4:admin",
            },
            "profiles": profile_directory(),
        })

    @http.route(
        "/agentic/v1/risk_classification",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def risk_classification(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
        operations = plan.get("operations") if isinstance(plan, dict) else None
        if not operations:
            operations = payload.get("operations")
        if isinstance(payload.get("operation"), str):
            operations = [payload]
        if not isinstance(operations, list) or not operations:
            return json_error(
                "invalid_classification_request",
                "Expected a non-empty operations list, plan.operations, or a single operation object.",
                400,
            )
        if len(operations) > 50:
            return json_error("too_many_operations", "risk_classification accepts at most 50 operations.", 400)

        classification = classify_operations_risk(operations)
        return json_response({
            "ok": True,
            "executes": False,
            "classification": classification,
            "policy": {
                "financial_models": sorted(FINANCIAL_MODELS),
                "destructive_operations": sorted(DESTRUCTIVE_OPERATIONS),
                "state_sensitive_fields": sorted(STATE_SENSITIVE_FIELDS),
                "approval_required_levels": ["medium", "high"],
            },
            "next_step": (
                "Create an approval request via /agentic/v1/approval_requests for medium/high risk before execute_plan."
                if classification["requires_approval"]
                else "Low risk: execute_plan may run this without a durable approval reference."
            ),
        })

    @http.route(
        "/agentic/v1/audit_logs",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def audit_logs(self, **_kwargs):
        """Plain (non-NL) audit log listing.

        POST body accepts the same ``company_id`` / ``all_companies`` best-effort
        company scoping as ``audit_query`` (AH-0181's follow-up): ``agentic.request.log``
        entries are not themselves tied to a company, so scoping is inferred per
        referenced record via the shared ``_audit_query_log_in_company_scope`` helper.
        Fail-open — see ``company_scope.note`` in the response.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
            return json_error("audit_log_unavailable", "The agentic.request.log model is not installed yet.", 503)

        payload = read_json()
        limit = min(bounded_limit(payload.get("limit", 50)), MAX_AUDIT_LOG_LIMIT)
        offset = bounded_offset(payload.get("offset"))
        include_payloads = optional_bool(payload.get("include_payloads"))
        if include_payloads is None:
            include_payloads = False
        domain = audit_log_domain(payload)
        log_model = request.env["agentic.request.log"].sudo()
        total_matching = log_model.search_count(domain)

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        if company_domain_clause is None:
            logs = log_model.search(domain, order="create_date desc, id desc", limit=limit, offset=offset)
            company_scoped = False
        else:
            # Mirrors audit_query's approach: request logs carry no direct
            # company_id, so fetch a wider window and filter/paginate client-side.
            internal_limit = min(1000, max((offset + limit) * 10, 500))
            candidates = log_model.search(domain, order="create_date desc, id desc", limit=internal_limit)
            company_field_cache = {}
            filtered = [
                log for log in candidates
                if _audit_query_log_in_company_scope(log, company_domain_clause, company_field_cache)
            ]
            logs = filtered[offset:offset + limit]
            company_scoped = True

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "filters": audit_log_filter_summary(payload, domain, limit, offset, include_payloads),
            "retention_policy": audit_log_retention_policy(log_model),
            "count": len(logs),
            "total_matching": total_matching,
            "logs": [serialize_audit_log(log, include_payloads) for log in logs],
            "company_scope": dict(company_scope["report"], **{
                "note": (
                    "Best-effort: only entries whose payload/response references a record id "
                    "on a company_id-carrying model are checked; entries with no identifiable "
                    "record id (or on models without company_id) always pass through."
                ),
            }),
            "company_scoped": company_scoped,
        })

    @http.route(
        "/agentic/v1/audit_query",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def audit_query(self, **_kwargs):
        """Natural-language audit log search.

        POST body:
        - ``query`` (required): free-text description of what to retrieve.
        - ``limit`` / ``include_payloads``: as before.
        - ``company_id`` / ``all_companies`` (optional): best-effort company
          scoping. ``agentic.request.log`` entries are not themselves tied to
          a company (they record API calls, not business records), so this
          filters out entries whose payload/response references record ids
          on a model that carries ``company_id`` and resolves to a *different*
          company than the caller's scope. Entries with no identifiable
          record id, or whose model has no ``company_id`` field, always pass
          through unfiltered (fail-open — see ``company_scope.note``).
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
            return json_error("audit_log_unavailable", "The agentic.request.log model is not installed yet.", 503)

        payload = read_json()
        query_text = required_string(payload, "query")
        if not query_text:
            return json_error("query_required", "Provide a 'query' string describing what audit logs to retrieve.", 400)

        limit = min(bounded_limit(payload.get("limit", 50)), MAX_AUDIT_LOG_LIMIT)
        include_payloads = optional_bool(payload.get("include_payloads")) or False

        parsed = parse_natural_language_query(query_text)
        domain = parsed["domain"]

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        log_model = request.env["agentic.request.log"].sudo()
        total_matching = log_model.search_count(domain)

        if company_domain_clause is None:
            logs = log_model.search(domain, order="create_date desc, id desc", limit=limit)
            company_scoped = False
        else:
            # Fetch a wider window and filter client-side, mirroring entity_timeline's
            # payload/response id-matching approach — request logs don't carry a
            # direct company_id, so scoping has to be inferred per referenced record.
            internal_limit = min(500, max(limit * 10, limit))
            candidates = log_model.search(domain, order="create_date desc, id desc", limit=internal_limit)
            logs = []
            company_scoped = True
            company_field_cache = {}
            for log in candidates:
                if len(logs) >= limit:
                    break
                if _audit_query_log_in_company_scope(log, company_domain_clause, company_field_cache):
                    logs.append(log)

        return json_response({
            "ok": True,
            "query": query_text,
            "parsed_query": parsed["interpretation"],
            "domain_applied": domain,
            "database": getattr(request.env.cr, "dbname", None),
            "retention_policy": audit_log_retention_policy(log_model),
            "count": len(logs),
            "total_matching": total_matching,
            "logs": [serialize_audit_log(log, include_payloads) for log in logs],
            "company_scope": dict(company_scope["report"], **{
                "note": (
                    "Best-effort: only entries whose payload/response references a record id "
                    "on a company_id-carrying model are checked; entries with no identifiable "
                    "record id (or on models without company_id) always pass through."
                ),
            }),
            "company_scoped": company_scoped,
        })

    @http.route(
        "/agentic/v1/events/stream",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        cors="*",
    )
    def events_stream(
        self,
        since=None,
        domains=None,
        poll_interval=None,
        max_polls=None,
        company_id=None,
        all_companies=None,
        company_cursor=None,
        **_kwargs,
    ):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        # AH-0183: business_events (the batch comprehension endpoint over the
        # same BUSINESS_EVENT_MODEL_CATALOG) has accepted company_id/
        # all_companies/company_cursor since AH-0140/AH-0179. This streaming
        # sibling never did -- every poll aggregated events across every
        # company. Query-string params arrive as plain strings here (this is
        # a GET type="http" route, not JSON-body read_json()), so
        # all_companies has to be coerced with optional_bool rather than
        # trusted as already-boolean the way resolve_company_scope expects
        # when called from a JSON POST body.
        scope_payload = {
            "company_id": company_id,
            "all_companies": optional_bool(all_companies),
            "company_cursor": company_cursor,
        }
        company_scope = resolve_company_scope(scope_payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        # Parse and clamp parameters
        try:
            poll_secs = max(2.0, min(float(poll_interval or 5), 30.0))
        except (TypeError, ValueError):
            poll_secs = 5.0
        try:
            n_polls = max(1, min(int(max_polls or 3), 10))
        except (TypeError, ValueError):
            n_polls = 3

        domain_filter = set(d.strip() for d in domains.split(",")) if domains else None

        # Resolve starting cursor: Last-Event-ID header > ?since param > now - 60s
        last_event_id = request.httprequest.headers.get("Last-Event-ID") or since
        if last_event_id:
            try:
                last_seen = odoo_fields.Datetime.from_string(last_event_id)
            except Exception:
                last_seen = odoo_fields.Datetime.now() - timedelta(seconds=60)
        else:
            last_seen = odoo_fields.Datetime.now() - timedelta(seconds=60)

        catalog = [
            (model, domain, fields)
            for model, domain, fields in BUSINESS_EVENT_MODEL_CATALOG
            if domain_filter is None or domain in domain_filter
        ]

        def generate():
            nonlocal last_seen
            # Tell the client to reconnect in 5s if the stream drops
            yield "retry: 5000\n\n"

            connect_ts = odoo_fields.Datetime.to_string(odoo_fields.Datetime.now())
            yield "event: connected\n"
            yield f"data: {json.dumps({'ok': True, 'since': odoo_fields.Datetime.to_string(last_seen), 'poll_interval': poll_secs, 'max_polls': n_polls, 'as_of': connect_ts, 'company_scope': company_scope['report']})}\n\n"

            for poll_num in range(n_polls):
                if poll_num > 0:
                    time.sleep(poll_secs)

                poll_since = last_seen
                now = odoo_fields.Datetime.now()
                events_found = []

                try:
                    for model, domain, fields in catalog:
                        result = normalized_model_events(
                            model, domain, fields, poll_since, 50, company_domain_clause
                        )
                        for evt in result.get("events", []):
                            events_found.append(evt)
                except Exception as exc:
                    yield "event: error\n"
                    yield f"data: {json.dumps({'error': str(exc), 'poll': poll_num + 1})}\n\n"
                    continue

                events_found.sort(key=lambda e: e.get("occurred_at") or "", reverse=False)
                last_seen = now
                ts_str = odoo_fields.Datetime.to_string(now)

                if events_found:
                    for evt in events_found:
                        yield f"id: {ts_str}\n"
                        yield "event: business_event\n"
                        yield f"data: {json.dumps(evt, default=str)}\n\n"
                else:
                    yield f"id: {ts_str}\n"
                    yield "event: heartbeat\n"
                    yield f"data: {json.dumps({'poll': poll_num + 1, 'of': n_polls, 'ts': ts_str, 'events': 0})}\n\n"

            final_ts = odoo_fields.Datetime.to_string(odoo_fields.Datetime.now())
            yield "event: stream_end\n"
            yield f"data: {json.dumps({'reconnect': True, 'since': final_ts, 'reason': 'max_polls_reached'})}\n\n"

        return Response(
            generate(),
            content_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
            },
        )

    @http.route(
        "/agentic/v1/approval_requests",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def approval_requests(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        if not approval_queue_available():
            return json_error("approval_queue_unavailable", "The agentic.approval.request model is not installed yet.", 503)

        payload = read_json()
        action = required_string(payload, "action")
        if not action:
            action = "create" if isinstance(payload.get("plan"), dict) or isinstance(payload.get("operations"), list) else "list"

        approval_model = request.env["agentic.approval.request"].sudo()
        if action == "create":
            plan, normalized, validation_error = approval_request_plan_and_ops(payload)
            if validation_error:
                return validation_error

            risk = required_string(payload, "risk") or infer_operations_risk(normalized)
            if risk not in {"low", "medium", "high"}:
                risk = infer_operations_risk(normalized)
            goal = required_string(payload, "goal") or plan.get("title") or plan.get("intent") or "Agentic action approval"
            record = approval_model.create({
                "name": f"Approval: {goal[:80]}",
                "goal": goal,
                "risk": risk,
                "requested_by": required_string(payload, "requested_by") or "agentic-api",
                "plan_json": json.dumps(plan, default=str, sort_keys=True),
                "normalized_operations_json": json.dumps(normalized, default=str, sort_keys=True),
                "approval_note": required_string(payload, "approval_note"),
            })
            return json_response({
                "ok": True,
                "approval_request": serialize_approval_request(record, include_plan=True),
                "execution_contract": {
                    "execute_endpoint": "/agentic/v1/execute_plan",
                    "approval_reference": record.approval_reference,
                    "next_step": "An Odoo operator must approve this request before execute_plan can consume the AHR reference.",
                },
            }, status=201)

        if action != "list":
            return json_error("unsupported_approval_action", "approval_requests supports action=create or action=list.", 400)

        limit = min(bounded_limit(payload.get("limit", 50)), 100)
        offset = bounded_offset(payload.get("offset"))
        domain = approval_request_domain(payload)
        sort = required_string(payload, "sort") or "newest"
        if sort not in APPROVAL_REQUEST_SORT_ORDERS:
            return json_error(
                "invalid_sort",
                f"sort must be one of: {', '.join(sorted(APPROVAL_REQUEST_SORT_ORDERS))}.",
                400,
            )

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        total_matching = approval_model.search_count(domain)
        if company_domain_clause is None:
            company_scoped = False
            if sort == "risk":
                # Selection field order is alphabetical ("high" < "low" < "medium"), not
                # severity, so a SQL `order=` string can't put high-risk first. Fetch the
                # full matching set unordered and rank in Python instead — matches the
                # "oldest unactioned approval" style view named in AH-0175's follow-up.
                all_records = approval_model.search(domain)
                ranked = sorted(
                    all_records,
                    key=lambda rec: (-APPROVAL_RISK_RANK.get(rec.risk, 0), rec.create_date, rec.id),
                )
                records = approval_model.concat(*ranked[offset:offset + limit])
            else:
                records = approval_model.search(
                    domain, order=APPROVAL_REQUEST_SORT_ORDERS[sort], limit=limit, offset=offset
                )
        else:
            # approval_reference carries no direct company_id (AH-0195, same gap
            # AH-0194 closed for watchlist): fetch a wider candidate window ordered as
            # requested, then drop requests whose write operations target records
            # outside the resolved company scope, filtering/paginating client-side.
            company_scoped = True
            company_field_cache = {}
            if sort == "risk":
                all_records = approval_model.search(domain)
                ranked = sorted(
                    all_records,
                    key=lambda rec: (-APPROVAL_RISK_RANK.get(rec.risk, 0), rec.create_date, rec.id),
                )
                candidates = approval_model.concat(*ranked)
            else:
                internal_limit = min(1000, max((offset + limit) * 10, 500))
                candidates = approval_model.search(
                    domain, order=APPROVAL_REQUEST_SORT_ORDERS[sort], limit=internal_limit
                )
            # AH-0227: candidates whose own `company_id` is already set (the stored
            # field added in AH-0226) need no per-record inference at all -- a single
            # batched search against `company_domain_clause` tells us exactly which of
            # those ids are in scope, replacing what would otherwise be one
            # `_approval_request_in_company_scope` call (and, pre-AH-0226, a whole
            # operations-walk) per record. Only candidates with no `company_id` set
            # (older rows, or ones where creation-time inference was ambiguous) still
            # go through the per-record inference fallback.
            with_company_ids = [rec.id for rec in candidates if rec.company_id]
            in_scope_with_company_ids = set()
            if with_company_ids:
                in_scope_with_company_ids = set(
                    approval_model.search(
                        [("id", "in", with_company_ids)] + list(company_domain_clause)
                    ).ids
                )
            filtered = [
                rec for rec in candidates
                if (
                    rec.id in in_scope_with_company_ids
                    if rec.company_id
                    else _approval_request_in_company_scope(rec, company_domain_clause, company_field_cache)
                )
            ]
            records = approval_model.concat(*filtered[offset:offset + limit])
        # A caller filtering down to one specific approval_reference (e.g. to inspect
        # what exactly was approved before resubmitting to execute_plan, or to debug
        # an approval_reference_plan_mismatch) is doing a single-record lookup, not a
        # browse — surface the same plan/normalized_operations/approval_note detail
        # that "action": "create" already returns, instead of forcing them into the
        # Odoo UI to read plan_json. Also honor an explicit include_plan flag for
        # multi-record listings that still want full detail.
        requested_reference = required_string(payload, "approval_reference")
        include_plan = bool(requested_reference) or bool(payload.get("include_plan"))
        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "filters": {
                "status": required_string(payload, "status") or None,
                "risk": required_string(payload, "risk") or None,
                "approval_reference": requested_reference or None,
                "sort": sort,
                "limit": limit,
                "offset": offset,
            },
            "count": len(records),
            "total_matching": total_matching,
            "approval_requests": [
                serialize_approval_request(record, include_plan=include_plan) for record in records
            ],
            "company_scope": dict(company_scope["report"], **{
                "note": (
                    "Best-effort: only requests whose write operations reference a record id "
                    "on a company_id-carrying model are checked; requests with no such write "
                    "operation (create/search_read-only plans) always pass through."
                ),
            }),
            "company_scoped": company_scoped,
        })

    @http.route(
        "/agentic/v1/action_plan",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def action_plan(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        goal = required_string(payload, "goal")
        if not goal:
            return json_error("missing_goal", "Expected JSON field 'goal'.", 400)

        template = select_action_plan_template(goal)
        unavailable_models = unavailable_required_models(template)
        module_gap_check = (
            saas_onboarding_gap_for_unavailable_models(unavailable_models) if unavailable_models else None
        )
        classification = classify_operations_risk(template.get("operations") or [])
        risk = template.get("risk") or classification["risk"]
        approval_required = bool(template.get("approval_required") or risk in {"medium", "high"})
        missing_inputs = list(template.get("required_inputs") or [])
        candidate_values = payload.get("candidate_values") if isinstance(payload.get("candidate_values"), dict) else {}

        return json_response({
            "ok": True,
            "goal": goal,
            "executes": False,
            "plan": {
                "intent": template["intent"],
                "title": template["title"],
                "risk": risk,
                "approval_required": approval_required,
                "status": "blocked" if unavailable_models else "draft",
                "confidence": action_plan_confidence(goal, template),
                "required_inputs": missing_inputs,
                "optional_inputs": template.get("optional_inputs") or [],
                "candidate_values": candidate_values,
                "unavailable_models": unavailable_models,
                "module_gap_check": module_gap_check,
                "operations": template["operations"],
                "risk_classification": {
                    "risk": classification["risk"],
                    "financial": classification["financial"],
                    "destructive": classification["destructive"],
                    "requires_approval": classification["requires_approval"],
                    "requires_durable_approval_reference": classification["requires_durable_approval_reference"],
                    "summary": classification["summary"],
                },
                "risk_factors": classification["factors"],
                "execution_contract": {
                    "execute_endpoint": "/agentic/v1/execute_plan",
                    "available": True,
                    "approval_queue_endpoint": "/agentic/v1/approval_requests",
                    "current_next_step": "Review, replace payload_template placeholders with concrete payload values, create an approval request, then call execute_plan with approved=true and the approved AHR reference.",
                },
            },
            "guardrails": [
                "This endpoint never creates, writes, confirms, posts, cancels, or calls model methods.",
                "Financial, inventory workflow, and arbitrary method actions remain approval-required; use approval_requests for durable review.",
                "Use search_read/schema/capabilities to resolve IDs and validate fields before execution.",
            ],
        })

    @http.route(
        "/agentic/v1/plan_and_submit",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def plan_and_submit(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        goal = required_string(payload, "goal")
        if not goal:
            return json_error("missing_goal", "Expected JSON field 'goal'.", 400)

        template = select_action_plan_template(goal)
        unavailable_models = unavailable_required_models(template)
        module_gap_check = (
            saas_onboarding_gap_for_unavailable_models(unavailable_models) if unavailable_models else None
        )
        classification = classify_operations_risk(template.get("operations") or [])
        risk = template.get("risk") or classification["risk"]
        approval_required = bool(template.get("approval_required") or risk in {"medium", "high"})
        candidate_values = payload.get("candidate_values") if isinstance(payload.get("candidate_values"), dict) else {}

        base_plan = {
            "intent": template["intent"],
            "title": template["title"],
            "risk": risk,
            "approval_required": approval_required,
            "required_inputs": list(template.get("required_inputs") or []),
            "optional_inputs": template.get("optional_inputs") or [],
            "candidate_values": candidate_values,
            "unavailable_models": unavailable_models,
            "module_gap_check": module_gap_check,
        }

        if unavailable_models:
            if module_gap_check and module_gap_check.get("narrative"):
                next_step = (
                    f"{module_gap_check['narrative']} Once installed, call plan_and_submit again with the "
                    "same goal (and candidate_values) to submit the resolved plan for approval."
                )
                install_order = module_gap_check.get("install_order") or []
                order_note = f" (install order: {' -> '.join(install_order)})" if install_order else ""
                suggested_approval_note = (
                    f"Blocked on goal '{goal}': requires module(s) "
                    f"{', '.join(module_gap_check.get('required_modules') or [])}{order_note}."
                )
            else:
                next_step = (
                    "Resolve module_gap_check (see /agentic/v1/saas_onboarding) and install the required "
                    "module(s) before this goal can be planned further."
                )
                suggested_approval_note = None
            return json_response({
                "ok": True,
                "goal": goal,
                "status": "blocked",
                "plan": base_plan,
                "next_step": next_step,
                "suggested_approval_note": suggested_approval_note,
            })

        resolved_operations, unresolved_placeholders = resolve_operation_placeholders(
            template.get("operations") or [], candidate_values
        )
        base_plan["operations"] = resolved_operations

        if unresolved_placeholders:
            return json_response({
                "ok": True,
                "goal": goal,
                "status": "needs_input",
                "plan": base_plan,
                "unresolved_placeholders": unresolved_placeholders,
                "next_step": "Call again with 'candidate_values' mapping each placeholder string above to a concrete value, e.g. {\"<customer name>\": \"Acme Corp\"}.",
            })

        executable_operations = [
            {
                "operation": operation.get("operation"),
                "model": operation.get("model"),
                "purpose": operation.get("purpose"),
                "payload": operation.get("payload_template"),
            }
            for operation in resolved_operations
        ]
        normalized, validation_error = normalize_execution_operations(executable_operations)
        if validation_error:
            return json_response({
                "ok": True,
                "goal": goal,
                "status": "not_approval_eligible",
                "plan": base_plan,
                "reason": "One or more plan operations are not search_read/create/write and cannot be submitted to the approval queue directly. Review the plan and execute comprehension calls manually.",
            })

        if not approval_queue_available():
            return json_error("approval_queue_unavailable", "The agentic.approval.request model is not installed yet.", 503)

        approval_model = request.env["agentic.approval.request"].sudo()
        record = approval_model.create({
            "name": f"Approval: {template['title'][:80]}",
            "goal": goal,
            "risk": risk,
            "requested_by": required_string(payload, "requested_by") or "agentic-api",
            "plan_json": json.dumps(
                {"title": template["title"], "intent": template["intent"], "operations": resolved_operations},
                default=str,
                sort_keys=True,
            ),
            "normalized_operations_json": json.dumps(normalized, default=str, sort_keys=True),
            "approval_note": required_string(payload, "approval_note"),
        })
        return json_response({
            "ok": True,
            "goal": goal,
            "status": "submitted_for_approval",
            "plan": base_plan,
            "approval_request": serialize_approval_request(record, include_plan=True),
            "execution_contract": {
                "execute_endpoint": "/agentic/v1/execute_plan",
                "approval_reference": record.approval_reference,
                "next_step": "An Odoo operator must approve this request (backend or /agentic/ui/approvals) before execute_plan can consume the AHR reference.",
            },
        }, status=201)

    @http.route(
        "/agentic/v1/execute_plan",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def execute_plan(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        approved = optional_bool(payload.get("approved"))
        if approved is not True:
            return json_error("approval_required", "Expected approved=true before executing a plan.", 403)

        approval_reference = required_string(payload, "approval_reference")
        plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
        operations = plan.get("operations") if isinstance(plan, dict) else None
        if not isinstance(operations, list) or not operations:
            return json_error("invalid_plan", "Expected a non-empty operations list.", 400)
        if len(operations) > 10:
            return json_error("too_many_operations", "execute_plan accepts at most 10 operations per request.", 400)

        normalized, validation_error = normalize_execution_operations(
            operations, plan_all_companies=optional_bool(payload.get("all_companies"))
        )
        if validation_error:
            return validation_error

        classification = classify_operations_risk(normalized)
        profile_error = enforce_profile("execute_plan", financial=classification["financial"])
        if profile_error:
            return profile_error

        if requires_durable_approval_reference(normalized) and not is_durable_approval_reference(approval_reference):
            return json_error(
                "durable_approval_required",
                "Medium/high risk create/write operations require an approved AHR approval_reference from /agentic/v1/approval_requests.",
                403,
            )

        approval_request = None
        if is_durable_approval_reference(approval_reference):
            approval_request = validate_approval_reference(approval_reference, normalized)
            if isinstance(approval_request, Response):
                return approval_request

        results = []
        try:
            with request.env.cr.savepoint():
                for operation in normalized:
                    results.append(execute_operation(operation))
                if approval_request:
                    hints = rollback_hints(normalized, results)
                    approval_request.action_mark_consumed(
                        execution_result_json=json.dumps({
                            "executed_count": len(results),
                            "rollback_hints": hints,
                        }, default=str)
                    )
        except ExecutionPlanError as error:
            return json_error(error.code, error.message, error.status)

        hints = rollback_hints(normalized, results)
        return json_response({
            "ok": True,
            "approved": True,
            "approval_reference": approval_reference or None,
            "executed_count": len(results),
            "results": results,
            "audit": {
                "request_log": "This execute_plan request and response are captured in agentic.request.log.",
                "rollback_scope": "Operations run inside one database savepoint; execution errors roll back this plan batch.",
                "approval_request": serialize_approval_request(approval_request, include_execution_result=True) if approval_request else None,
            },
            "rollback_hints": hints,
        })

    @http.route(
        "/agentic/v1/okf_bundle",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def okf_bundle(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        sample_limit = min(bounded_limit(payload.get("sample_limit", SNAPSHOT_SAMPLE_LIMIT)), 10)
        bundle = build_okf_bundle(sample_limit)
        return json_response({
            "ok": True,
            "okf_version": "0.1",
            "bundle_name": bundle["bundle_name"],
            "generated_at": bundle["generated_at"],
            "file_count": len(bundle["files"]),
            "files": bundle["files"],
            "usage": {
                "format": "Each file entry contains an OKF markdown document. Write the paths and contents to a directory to materialize the bundle.",
                "spec": "https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md",
            },
        })

    @http.route(
        "/agentic/v1/create",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def create(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        model_name = required_string(payload, "model")
        profile_error = enforce_profile("create", financial=model_name in FINANCIAL_MODELS)
        if profile_error:
            return profile_error
        model = get_model(model_name)
        if isinstance(model, Response):
            return model

        values = payload.get("values")
        if not isinstance(values, dict):
            return json_error("invalid_values", "Expected object field 'values'.", 400)

        values = apply_create_company_default(model, values)
        record = model.create(values)
        return json_response({
            "ok": True,
            "id": record.id,
            "display_name": record.display_name,
        })

    @http.route(
        "/agentic/v1/write",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def write(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        model_name = required_string(payload, "model")
        profile_error = enforce_profile("write", financial=model_name in FINANCIAL_MODELS)
        if profile_error:
            return profile_error
        model = get_model(model_name)
        if isinstance(model, Response):
            return model

        ids = payload.get("ids")
        values = payload.get("values")
        if not isinstance(ids, list) or not all(isinstance(item, int) for item in ids):
            return json_error("invalid_ids", "Expected integer list field 'ids'.", 400)
        if not isinstance(values, dict):
            return json_error("invalid_values", "Expected object field 'values'.", 400)

        records = model.browse(ids).exists()
        if not optional_bool(payload.get("all_companies")):
            blocked = foreign_company_records(model, records)
            if blocked:
                return json_error(
                    "cross_company_write_blocked",
                    f"Refusing to write {len(blocked)} record(s) belonging to a different company than the "
                    "caller's active company. Pass all_companies=true to override.",
                    403,
                )
        records.write(values)
        return json_response({
            "ok": True,
            "updated": len(records),
            "ids": records.ids,
        })

    @http.route(
        "/agentic/v1/call",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def call(self, **_kwargs):
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("call")
        if profile_error:
            return profile_error

        payload = read_json()
        model = get_model(required_string(payload, "model"))
        if isinstance(model, Response):
            return model

        method = required_string(payload, "method")
        if not method:
            return json_error("missing_method", "Expected JSON field 'method'.", 400)
        if method.startswith("_"):
            return json_error("private_method", "Private model methods are not callable.", 403)

        args = payload.get("args") or []
        kwargs = payload.get("kwargs") or {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            return json_error("invalid_call", "Expected 'args' list and 'kwargs' object.", 400)

        # AH-0153 follow-up: `call` had no company guard at all. Unlike
        # create/write, `call` has no dedicated `ids` field — the Odoo
        # convention for arbitrary method calls is that the first positional
        # arg is the id list the method operates on (e.g. action methods
        # invoked from a wizard: `model.method(ids, ...)`). When that
        # convention is detected, apply the same cross-company block used by
        # `write`/`execute_plan`, so an agent cannot use `call` as a
        # back door around company scoping. Methods that don't follow this
        # convention (e.g. no positional args, or a non-id first arg) are
        # left untouched — this is a best-effort guard, not a guarantee.
        #
        # AH-0155 (follow-up from AH-0154's live smoke test): when this id-list
        # convention is detected, also `.browse()` the ids into `model` before
        # invoking, and drop them from the positional args passed to the
        # method. Previously `getattr(model, method)(*args, **kwargs)` always
        # called the method on an unbound, always-empty recordset and passed
        # the id list itself as a plain positional arg — so instance methods
        # like `write`/`unlink`, which expect `self` to already be bound to
        # specific records and take at most one extra positional arg, raised
        # `TypeError: ...write() takes 2 positional arguments but 3 were
        # given`. Binding the ids into `model` first makes those calls behave
        # like real Odoo ORM calls, and means the company guard above now
        # gates a call that actually succeeds, not one that would have failed
        # with TypeError regardless.
        call_model = model
        call_args = args
        ids_arg = (
            args[0]
            if args and isinstance(args[0], list) and args[0]
            and all(isinstance(item, int) for item in args[0])
            else None
        )
        if ids_arg is not None:
            call_model = model.browse(ids_arg)
            call_args = args[1:]

            if not optional_bool(payload.get("all_companies")):
                blocked = foreign_company_records(model, call_model.exists())
                if blocked:
                    return json_error(
                        "cross_company_write_blocked",
                        f"Refusing to call '{method}' with {len(blocked)} id(s) belonging to a different "
                        "company than the caller's active company. Pass all_companies=true to override.",
                        403,
                    )

        result = getattr(call_model, method)(*call_args, **kwargs)
        return json_response({
            "ok": True,
            "result": jsonable(result),
        })

    @http.route(
        "/agentic/v1/agent_context",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def agent_context(self, **_kwargs):
        """Session-priming bundle: capabilities summary + business snapshot (counts only) +
        pending approvals + recent events headline.

        Accepts an optional ``since`` ISO-8601 timestamp (POST body or GET query param).
        When provided, only events after that cursor are returned so agents can do
        incremental refreshes without re-fetching the full 3-day window.
        The response always includes ``next_since`` (equals ``as_of``) so the caller
        can chain successive calls: since=response["next_since"].

        Replaces 3–4 sequential calls with a single low-latency handshake so an
        agent can reason about the current ERP state before choosing its first action.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()

        # ── Resolve 'since' cursor (POST body > GET query param > default 3 days) ──
        since_raw = payload.get("since") or _kwargs.get("since")
        since_explicit = False
        if since_raw and isinstance(since_raw, str):
            try:
                since_dt = odoo_fields.Datetime.from_string(since_raw.replace("T", " ").split("+")[0][:19])
                since_explicit = True
            except Exception:
                since_dt = None
        else:
            since_dt = None
        if since_dt is None:
            since_dt = odoo_fields.Datetime.now() - timedelta(days=3)
        now_dt = odoo_fields.Datetime.now()
        next_since = odoo_fields.Datetime.to_string(now_dt)
        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]

        # ── Capabilities summary ────────────────────────────────────────────────
        modules = installed_modules()
        profile_name, _, _ = resolve_active_profile()
        caps_summary = {
            "api_version": _addon_version(),
            "installed_module_count": len(modules),
            "operation_count": len(ALLOWED_OPERATIONS),
            "active_profile": profile_name,
        }

        # ── Business snapshot (counts only, no sample records) ─────────────────
        surface = [
            model_snapshot(model, domain, [], 0, company_scope["domain_clause"])
            for model, domain, _fields in ERP_MODEL_CATALOG
        ]
        available = [item for item in surface if item["available"]]
        trend = business_snapshot_trend(surface)
        snapshot_summary = {
            "company": company_snapshot(),
            "available_domain_count": len(available),
            "total_domain_count": len(surface),
            "record_counts": {
                item["domain"]: item["count"]
                for item in available
            },
            "trend_changes": len(trend.get("changes") or []),
            "net_count_delta": sum(c.get("delta", 0) for c in (trend.get("changes") or [])),
        }

        # ── Pending approvals ──────────────────────────────────────────────────
        approvals_summary = _agent_context_approvals()

        # ── Events headline (since cursor or last 3 days, up to 10 events) ─────
        model_results = [
            normalized_model_events(
                model, domain, requested_fields, since_dt, 10, company_scope["domain_clause"]
            )
            for model, domain, requested_fields in BUSINESS_EVENT_MODEL_CATALOG
        ]
        all_events = sorted(
            [e for r in model_results for e in r["events"]],
            key=lambda e: e["occurred_at"] or "",
            reverse=True,
        )[:10]
        events_summary = {
            "since": odoo_fields.Datetime.to_string(since_dt),
            "since_explicit": since_explicit,
            "count": len(all_events),
            "events": [
                {
                    "domain": e.get("domain"),
                    "event_type": e.get("event_type"),
                    "actor": e.get("actor"),
                    "occurred_at": e.get("occurred_at"),
                    "summary": e.get("summary"),
                }
                for e in all_events
            ],
        }

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "as_of": next_since,
            "next_since": next_since,
            "agent_hint": (
                "Use this context to orient your session. "
                "Pass 'since': <next_since> on subsequent calls to receive only new events. "
                "Inspect 'snapshot' for model coverage and record counts, "
                "'approvals' for actions awaiting human review, "
                "and 'events' for the most recent business activity. "
                "Call /agentic/v1/business_cockpit for financial metrics or "
                "/agentic/v1/action_plan to plan a workflow."
            ),
            "company_scope": company_scope["report"],
            "capabilities": caps_summary,
            "snapshot": snapshot_summary,
            "approvals": approvals_summary,
            "events": events_summary,
        })


    @http.route(
        "/agentic/v1/agent_digest",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def agent_digest(self, **_kwargs):
        """Morning-briefing digest: ranked alerts + recommended actions + narrative headline.

        Synthesises cockpit metrics, business events, and pending approvals into a
        structured payload ready for an AI assistant to relay to a human executive.

        Optional POST body params:
        - ``period``: "today" | "week" | "month" (default "today") — scopes
          the recent-events window used to detect new activity.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        payload = read_json()
        period = (payload.get("period") or _kwargs.get("period") or "today").lower()
        period_days = {"today": 1, "week": 7, "month": 30}.get(period, 1)

        now_dt = odoo_fields.Datetime.now()
        since_dt = now_dt - timedelta(days=period_days)
        as_of = odoo_fields.Datetime.to_string(now_dt)
        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        # ── Cockpit metrics (reuse existing helpers) ────────────────────────────
        currency = company_currency_name()
        cockpit_limit = 50
        revenue = cockpit_revenue(cockpit_limit, currency, company_domain_clause)
        pipeline = cockpit_pipeline(cockpit_limit, currency, company_domain_clause)
        cash = cockpit_cash(cockpit_limit, currency, company_domain_clause)
        inventory = cockpit_inventory_risk(cockpit_limit, company_domain_clause)
        delivery = cockpit_delivery_risk(cockpit_limit, company_domain_clause)
        approvals = cockpit_approvals(cockpit_limit)

        metrics = {
            "currency": currency,
            "confirmed_revenue_count": revenue.get("confirmed_count") if revenue.get("available") else None,
            "confirmed_revenue_total": revenue.get("confirmed_total") if revenue.get("available") else None,
            "pipeline_open_count": pipeline.get("open_count") if pipeline.get("available") else None,
            "pipeline_weighted_total": pipeline.get("weighted_total") if pipeline.get("available") else None,
            "open_receivables_count": cash.get("open_receivables_count") if cash.get("available") else None,
            "open_payables_count": cash.get("open_payables_count") if cash.get("available") else None,
            "negative_stock_count": inventory.get("negative_stock_count") if inventory.get("available") else None,
            "overdue_delivery_count": delivery.get("overdue_outgoing_count") if delivery.get("available") else None,
            "pending_approval_count": approvals.get("pending_count") if approvals.get("available") else None,
            "pending_high_risk_approval_count": approvals.get("pending_high_risk_count") if approvals.get("available") else None,
        }

        # ── Business events in the period window ────────────────────────────────
        model_results = [
            normalized_model_events(
                model, domain, requested_fields, since_dt, 5, company_domain_clause
            )
            for model, domain, requested_fields in BUSINESS_EVENT_MODEL_CATALOG
        ]
        recent_events = sorted(
            [e for r in model_results for e in r["events"]],
            key=lambda e: e["occurred_at"] or "",
            reverse=True,
        )[:10]
        active_domains = [r["domain"] for r in model_results if r.get("available") and r.get("count")]

        # ── Build ranked alerts ──────────────────────────────────────────────────
        alerts = _digest_alerts(metrics, approvals, delivery, inventory, cash, pipeline, revenue)

        # ── Build recommended next actions ───────────────────────────────────────
        recommendations = _digest_recommendations(alerts, metrics)

        # ── Compose narrative headline ───────────────────────────────────────────
        critical_count = sum(1 for a in alerts if a["severity"] == "critical")
        warning_count = sum(1 for a in alerts if a["severity"] == "warning")
        headline_parts = []
        if critical_count:
            headline_parts.append(f"{critical_count} critical alert{'s' if critical_count > 1 else ''}")
        if warning_count:
            headline_parts.append(f"{warning_count} warning{'s' if warning_count > 1 else ''}")
        if not headline_parts:
            headline_parts.append("no urgent alerts")
        rev_total = metrics.get("confirmed_revenue_total")
        if rev_total is not None:
            headline_parts.append(f"confirmed revenue {rev_total:,.0f} {currency}")
        pip_total = metrics.get("pipeline_weighted_total")
        if pip_total is not None:
            headline_parts.append(f"pipeline {pip_total:,.0f} {currency} weighted")
        headline = "Business digest — " + "; ".join(headline_parts) + "."

        briefing_lines = [
            f"As of {as_of} (period: {period}):",
            *(f"  [{a['severity'].upper()}] {a['title']}: {a['detail']}" for a in alerts),
        ]
        if not alerts:
            briefing_lines.append("  No alerts detected. Business operations appear nominal.")
        if recommendations:
            briefing_lines.append("Recommended actions:")
            briefing_lines.extend(f"  {i+1}. {r['action']}" for i, r in enumerate(recommendations))
        briefing = "\n".join(briefing_lines)

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "as_of": as_of,
            "period": period,
            "period_days": period_days,
            "company_scope": company_scope["report"],
            "headline": headline,
            "briefing": briefing,
            "alert_count": len(alerts),
            "critical_count": critical_count,
            "warning_count": warning_count,
            "alerts": alerts,
            "recommendations": recommendations,
            "metrics": metrics,
            "recent_events": {
                "period_days": period_days,
                "active_domains": active_domains,
                "count": len(recent_events),
                "events": [
                    {
                        "domain": e.get("domain"),
                        "event_type": e.get("event_type"),
                        "actor": e.get("actor"),
                        "occurred_at": e.get("occurred_at"),
                        "summary": e.get("summary"),
                    }
                    for e in recent_events
                ],
            },
            "agent_hint": (
                "Relay 'headline' as a one-line briefing to the human. "
                "Use 'briefing' for a structured text summary. "
                "Inspect 'alerts' for ranked issues and 'recommendations' for suggested next steps. "
                "Call /agentic/v1/business_cockpit for full financial detail or "
                "/agentic/v1/action_plan to plan a corrective workflow."
            ),
        })

    @http.route(
        "/agentic/v1/nl_search",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def nl_search(self, **_kwargs):
        """Natural-language record search: find Odoo records without knowing model names.

        POST body:
        - ``query`` (required): free text describing what to find.
          Examples: "overdue invoices for TechCorp", "pending purchase orders this week",
          "confirmed sale orders above 10000", "CRM opportunities for Globant".
        - ``limit`` (optional): max records (default 20, max 100).
        - ``fields`` (optional): additional fields to include beyond entity defaults.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()
        query_text = required_string(payload, "query")
        if not query_text:
            return json_error("query_required", "Provide a 'query' string describing the records to find.", 400)

        limit = min(bounded_limit(payload.get("limit", 20)), 100)
        extra_fields = payload.get("fields") or []
        if not isinstance(extra_fields, list):
            extra_fields = []

        parsed = parse_nl_search_query(query_text)
        entity = parsed["entity"]
        model_name = entity["model"]
        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        if not model_exists(model_name):
            return json_response({
                "ok": True,
                "query": query_text,
                "parsed_query": parsed["interpretation"],
                "entity": entity["label"],
                "model": model_name,
                "domain": parsed["domain"],
                "count": 0,
                "total_matching": 0,
                "results": [],
                "note": f"The model '{model_name}' is not installed in this Odoo instance.",
            })

        model = request.env[model_name].sudo()
        all_fields = model.fields_get(attributes=["type"])
        fields_to_fetch = [
            f for f in (list(entity["key_fields"]) + [f for f in extra_fields if f not in entity["key_fields"]])
            if f in all_fields
        ]
        if "id" not in fields_to_fetch:
            fields_to_fetch.insert(0, "id")

        company_scoped = bool(company_domain_clause) and "company_id" in all_fields
        search_domain = (list(company_domain_clause) + parsed["domain"]) if company_scoped else parsed["domain"]

        try:
            records = model.search_read(
                search_domain,
                fields=fields_to_fetch,
                limit=limit,
                order=default_order(model),
            )
            total = model.search_count(search_domain)
        except Exception as exc:
            return json_error("search_failed", str(exc), 500)

        return json_response({
            "ok": True,
            "query": query_text,
            "parsed_query": parsed["interpretation"],
            "entity": entity["label"],
            "model": model_name,
            "domain": search_domain,
            "company_scope": {**company_scope["report"], "company_scoped": company_scoped},
            "fields": fields_to_fetch,
            "count": len(records),
            "total_matching": total,
            "results": [jsonable(r) for r in records],
            "agent_hint": (
                f"These are {entity['label']} records matching your natural-language query. "
                "Use /agentic/v1/action_plan to plan follow-up operations, or "
                "/agentic/v1/execute_plan (with an approved AHR reference) to apply changes."
            ),
        })

    @http.route(
        "/agentic/v1/entity_summary",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def entity_summary(self, **_kwargs):
        """Deep-dive summary for a single Odoo record.

        POST body:
        - ``model`` (required): Odoo model name (e.g. "sale.order", "account.move")
          or entity alias (e.g. "invoice", "sale_order", "opportunity", "delivery").
        - ``id`` (required): integer record ID.
        - ``fields`` (optional): list of additional Odoo field names to include.
        - ``company_id`` / ``all_companies`` (optional): same company-scoping
          contract as ``business_snapshot``/``nl_search``. When the resolved
          model carries ``company_id``, a record belonging to a different
          company reports ``not_found`` rather than leaking its data.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()
        if not isinstance(payload, dict):
            return json_error("invalid_body", "POST body must be a JSON object.", 400)

        raw_model = required_string(payload, "model")
        if not raw_model:
            return json_error("model_required", "Provide a 'model' string (e.g. 'sale.order') or alias (e.g. 'invoice').", 400)

        model_name = ENTITY_SUMMARY_ALIASES.get(raw_model.lower().strip(), raw_model.strip())

        raw_id = payload.get("id")
        try:
            record_id = int(raw_id)
        except (TypeError, ValueError):
            return json_error("id_required", "Provide an integer 'id' for the record.", 400)

        extra_fields = payload.get("fields") or []
        if not isinstance(extra_fields, list):
            extra_fields = []

        if not model_exists(model_name):
            return json_error("model_not_found", f"Model '{model_name}' is not installed in this Odoo instance.", 404)

        model = request.env[model_name].sudo()
        try:
            available_fields = model.fields_get(attributes=["type", "string"])
        except Exception as exc:
            return json_error("fields_get_failed", str(exc), 500)

        config = ENTITY_SUMMARY_CONFIG.get(model_name, {})
        key_fields = list(config.get("key_fields", ["name"]))

        fields_to_fetch = []
        for f in key_fields + extra_fields:
            if f in available_fields and f not in fields_to_fetch:
                fields_to_fetch.append(f)
        for auto in ("id", "write_date", "create_date"):
            if auto in available_fields and auto not in fields_to_fetch:
                fields_to_fetch.append(auto)

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]
        entity_company_scoped = bool(company_domain_clause) and "company_id" in available_fields
        read_domain = [("id", "=", record_id)]
        if entity_company_scoped:
            read_domain = list(company_domain_clause) + read_domain

        try:
            records = model.search_read(read_domain, fields=fields_to_fetch, limit=1)
        except Exception as exc:
            return json_error("read_failed", str(exc), 500)

        if not records:
            return json_error("not_found", f"No {model_name} record with id={record_id}.", 404)

        record = records[0]

        relations = []
        for rel in config.get("relations", []):
            rel_model_name = rel["model"]
            if not model_exists(rel_model_name):
                continue
            try:
                domain = [(rel["field"], "=", record_id)] + list(rel.get("extra_domain") or [])
                count = request.env[rel_model_name].sudo().search_count(domain)
                relations.append({
                    "model": rel_model_name,
                    "label": rel["label"],
                    "count": count,
                    "filter_domain": domain,
                })
            except Exception:
                pass

        default_hints = [
            "Use /agentic/v1/action_plan to plan follow-up operations on this record.",
            "Use /agentic/v1/approval_requests to create an approval before any write.",
        ]

        return json_response({
            "ok": True,
            "model": model_name,
            "id": record_id,
            "entity_label": config.get("label", model_name),
            "record": jsonable(record),
            "fields_returned": fields_to_fetch,
            "relations": relations,
            "action_hints": config.get("action_hints", default_hints),
            "company_scope": company_scope["report"],
            "company_scoped": entity_company_scoped,
        })

    @http.route(
        "/agentic/v1/batch_entity_summary",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def batch_entity_summary(self, **_kwargs):
        """Bulk entity summary: inspect up to 20 records in one call.

        POST body:
        - ``entities`` (required): list of {model, id} objects. Model may be an alias.
        - ``fields`` (optional): extra field names to include in every record.
        - ``company_id`` / ``all_companies`` (optional): same company-scoping
          contract as ``entity_summary``, resolved once and applied to every
          entity whose model carries ``company_id``.

        Returns a results array with one entry per input entity, each either a
        full entity_summary payload (ok=True) or an error object (ok=False).
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()
        if not isinstance(payload, dict):
            return json_error("invalid_body", "POST body must be a JSON object.", 400)

        entities_input = payload.get("entities")
        if not isinstance(entities_input, list) or not entities_input:
            return json_error(
                "entities_required",
                "Provide 'entities': a non-empty list of {model, id} objects.",
                400,
            )

        MAX_BATCH = 20
        if len(entities_input) > MAX_BATCH:
            return json_error(
                "batch_too_large",
                f"Maximum {MAX_BATCH} entities per request. Received {len(entities_input)}.",
                400,
            )

        extra_fields = payload.get("fields") or []
        if not isinstance(extra_fields, list):
            extra_fields = []

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        results = []
        ok_count = 0
        error_count = 0

        for idx, item in enumerate(entities_input):
            if not isinstance(item, dict):
                results.append({
                    "ok": False,
                    "index": idx,
                    "error": "invalid_item",
                    "detail": "Each entity must be a {model, id} object.",
                })
                error_count += 1
                continue

            raw_model = item.get("model", "")
            raw_id = item.get("id")

            if not raw_model:
                results.append({
                    "ok": False,
                    "index": idx,
                    "error": "model_required",
                    "detail": "Each entity must include a 'model' string.",
                })
                error_count += 1
                continue

            try:
                record_id = int(raw_id)
            except (TypeError, ValueError):
                results.append({
                    "ok": False,
                    "index": idx,
                    "model": raw_model,
                    "error": "id_required",
                    "detail": "Each entity must include an integer 'id'.",
                })
                error_count += 1
                continue

            model_name = ENTITY_SUMMARY_ALIASES.get(raw_model.lower().strip(), raw_model.strip())

            if not model_exists(model_name):
                results.append({
                    "ok": False,
                    "index": idx,
                    "model": model_name,
                    "id": record_id,
                    "error": "model_not_found",
                    "detail": f"Model '{model_name}' is not installed in this Odoo instance.",
                })
                error_count += 1
                continue

            try:
                model = request.env[model_name].sudo()
                available_fields = model.fields_get(attributes=["type", "string"])
            except Exception as exc:
                results.append({
                    "ok": False,
                    "index": idx,
                    "model": model_name,
                    "id": record_id,
                    "error": "fields_get_failed",
                    "detail": str(exc),
                })
                error_count += 1
                continue

            config = ENTITY_SUMMARY_CONFIG.get(model_name, {})
            key_fields = list(config.get("key_fields", ["name"]))

            fields_to_fetch = []
            for f in key_fields + extra_fields:
                if f in available_fields and f not in fields_to_fetch:
                    fields_to_fetch.append(f)
            for auto in ("id", "write_date", "create_date"):
                if auto in available_fields and auto not in fields_to_fetch:
                    fields_to_fetch.append(auto)

            entity_company_scoped = bool(company_domain_clause) and "company_id" in available_fields
            read_domain = [("id", "=", record_id)]
            if entity_company_scoped:
                read_domain = list(company_domain_clause) + read_domain

            try:
                records = model.search_read(read_domain, fields=fields_to_fetch, limit=1)
            except Exception as exc:
                results.append({
                    "ok": False,
                    "index": idx,
                    "model": model_name,
                    "id": record_id,
                    "error": "read_failed",
                    "detail": str(exc),
                })
                error_count += 1
                continue

            if not records:
                results.append({
                    "ok": False,
                    "index": idx,
                    "model": model_name,
                    "id": record_id,
                    "error": "not_found",
                    "detail": f"No {model_name} record with id={record_id}.",
                })
                error_count += 1
                continue

            record = records[0]
            relations = []
            for rel in config.get("relations", []):
                rel_model_name = rel["model"]
                if not model_exists(rel_model_name):
                    continue
                try:
                    domain = [(rel["field"], "=", record_id)] + list(rel.get("extra_domain") or [])
                    count = request.env[rel_model_name].sudo().search_count(domain)
                    relations.append({
                        "model": rel_model_name,
                        "label": rel["label"],
                        "count": count,
                        "filter_domain": domain,
                    })
                except Exception:
                    pass

            default_hints = [
                "Use /agentic/v1/action_plan to plan follow-up operations on this record.",
                "Use /agentic/v1/approval_requests to create an approval before any write.",
            ]

            results.append({
                "ok": True,
                "index": idx,
                "model": model_name,
                "id": record_id,
                "entity_label": config.get("label", model_name),
                "record": jsonable(record),
                "fields_returned": fields_to_fetch,
                "relations": relations,
                "action_hints": config.get("action_hints", default_hints),
                "company_scoped": entity_company_scoped,
            })
            ok_count += 1

        return json_response({
            "ok": True,
            "total": len(entities_input),
            "ok_count": ok_count,
            "error_count": error_count,
            "results": results,
            "company_scope": company_scope["report"],
        })

    @http.route(
        "/agentic/v1/context_primer",
        type="http",
        auth="public",
        methods=["GET", "POST"],
        csrf=False,
        cors="*",
    )
    def context_primer(self, **_kwargs):
        """Ultra-fast session handshake: agent_context + agent_digest + top pending approvals.

        Combines in a single call:
        - Capabilities summary, business snapshot (counts + trend), and recent events
          (same as agent_context; accepts optional ``since`` cursor for incremental refresh).
        - Ranked alerts, recommendations, and a narrative headline/briefing
          (same as agent_digest; accepts optional ``period`` param).
        - Top pending approvals with their full normalized operations so the agent can
          immediately reason about what awaits human review.
        - Entity summaries for records targeted by write operations in those approvals
          so the agent knows the current state of the records it is about to change.

        Optional POST body params:
        - ``since``: ISO-8601 cursor — only events after this timestamp are returned.
        - ``period``: "today" | "week" | "month" — digest alert window (default "today").
        - ``max_approvals``: integer 1–5 — how many top pending approvals to deep-dive (default 3).
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()

        # ── Parameters ──────────────────────────────────────────────────────────
        since_raw = payload.get("since") or _kwargs.get("since")
        since_explicit = False
        if since_raw and isinstance(since_raw, str):
            try:
                since_dt = odoo_fields.Datetime.from_string(
                    since_raw.replace("T", " ").split("+")[0][:19]
                )
                since_explicit = True
            except Exception:
                since_dt = None
        else:
            since_dt = None
        if since_dt is None:
            since_dt = odoo_fields.Datetime.now() - timedelta(days=3)
        now_dt = odoo_fields.Datetime.now()
        as_of = odoo_fields.Datetime.to_string(now_dt)

        period = (payload.get("period") or _kwargs.get("period") or "today").lower()
        period_days = {"today": 1, "week": 7, "month": 30}.get(period, 1)

        try:
            max_approvals = max(1, min(5, int(payload.get("max_approvals") or 3)))
        except (TypeError, ValueError):
            max_approvals = 3

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        # ── Capabilities summary ─────────────────────────────────────────────────
        modules = installed_modules()
        profile_name, _, _ = resolve_active_profile()
        capabilities = {
            "api_version": _addon_version(),
            "installed_module_count": len(modules),
            "operation_count": len(ALLOWED_OPERATIONS),
            "active_profile": profile_name,
        }

        # ── Business snapshot (counts only, no sample records) ───────────────────
        surface = [
            model_snapshot(model, domain, [], 0, company_domain_clause)
            for model, domain, _fields in ERP_MODEL_CATALOG
        ]
        available = [item for item in surface if item["available"]]
        trend = business_snapshot_trend(surface)
        snapshot = {
            "company": company_snapshot(),
            "available_domain_count": len(available),
            "total_domain_count": len(surface),
            "record_counts": {item["domain"]: item["count"] for item in available},
            "trend_changes": len(trend.get("changes") or []),
            "net_count_delta": sum(c.get("delta", 0) for c in (trend.get("changes") or [])),
        }

        # ── Events headline (since cursor or last 3 days, up to 10) ─────────────
        event_results = [
            normalized_model_events(m, d, f, since_dt, 10, company_domain_clause)
            for m, d, f in BUSINESS_EVENT_MODEL_CATALOG
        ]
        all_events = sorted(
            [e for r in event_results for e in r["events"]],
            key=lambda e: e["occurred_at"] or "",
            reverse=True,
        )[:10]
        events = {
            "since": odoo_fields.Datetime.to_string(since_dt),
            "since_explicit": since_explicit,
            "count": len(all_events),
            "events": [
                {
                    "domain": e.get("domain"),
                    "event_type": e.get("event_type"),
                    "actor": e.get("actor"),
                    "occurred_at": e.get("occurred_at"),
                    "summary": e.get("summary"),
                }
                for e in all_events
            ],
        }

        # ── Digest: cockpit metrics → alerts → recommendations → narrative ───────
        currency = company_currency_name()
        cockpit_limit = 50
        revenue = cockpit_revenue(cockpit_limit, currency, company_domain_clause)
        pipeline = cockpit_pipeline(cockpit_limit, currency, company_domain_clause)
        cash = cockpit_cash(cockpit_limit, currency, company_domain_clause)
        inventory = cockpit_inventory_risk(cockpit_limit, company_domain_clause)
        delivery = cockpit_delivery_risk(cockpit_limit, company_domain_clause)
        approvals_cockpit = cockpit_approvals(cockpit_limit)

        metrics = {
            "currency": currency,
            "confirmed_revenue_count": revenue.get("confirmed_count") if revenue.get("available") else None,
            "confirmed_revenue_total": revenue.get("confirmed_total") if revenue.get("available") else None,
            "pipeline_open_count": pipeline.get("open_count") if pipeline.get("available") else None,
            "pipeline_weighted_total": pipeline.get("weighted_total") if pipeline.get("available") else None,
            "open_receivables_count": cash.get("open_receivables_count") if cash.get("available") else None,
            "open_payables_count": cash.get("open_payables_count") if cash.get("available") else None,
            "negative_stock_count": inventory.get("negative_stock_count") if inventory.get("available") else None,
            "overdue_delivery_count": delivery.get("overdue_outgoing_count") if delivery.get("available") else None,
            "pending_approval_count": approvals_cockpit.get("pending_count") if approvals_cockpit.get("available") else None,
            "pending_high_risk_approval_count": approvals_cockpit.get("pending_high_risk_count") if approvals_cockpit.get("available") else None,
        }

        alerts = _digest_alerts(metrics, approvals_cockpit, delivery, inventory, cash, pipeline, revenue)
        recommendations = _digest_recommendations(alerts, metrics)

        critical_count = sum(1 for a in alerts if a["severity"] == "critical")
        warning_count = sum(1 for a in alerts if a["severity"] == "warning")
        headline_parts = []
        if critical_count:
            headline_parts.append(f"{critical_count} critical alert{'s' if critical_count > 1 else ''}")
        if warning_count:
            headline_parts.append(f"{warning_count} warning{'s' if warning_count > 1 else ''}")
        if not headline_parts:
            headline_parts.append("no urgent alerts")
        rev_total = metrics.get("confirmed_revenue_total")
        if rev_total is not None:
            headline_parts.append(f"confirmed revenue {rev_total:,.0f} {currency}")
        pip_total = metrics.get("pipeline_weighted_total")
        if pip_total is not None:
            headline_parts.append(f"pipeline {pip_total:,.0f} {currency} weighted")
        headline = "Business digest — " + "; ".join(headline_parts) + "."
        briefing_lines = [f"As of {as_of} (period: {period}):"]
        briefing_lines += [
            f"  [{a['severity'].upper()}] {a['title']}: {a['detail']}" for a in alerts
        ]
        if not alerts:
            briefing_lines.append("  No alerts detected. Business operations appear nominal.")
        if recommendations:
            briefing_lines.append("Recommended actions:")
            briefing_lines += [f"  {i+1}. {r['action']}" for i, r in enumerate(recommendations)]
        briefing = "\n".join(briefing_lines)

        # ── Top pending approvals (with full plan/operations) ────────────────────
        top_approvals = []
        approval_entities = []
        if model_exists("agentic.approval.request") and table_exists("agentic_approval_request"):
            approval_model = request.env["agentic.approval.request"].sudo()
            # Fetch highest-risk pending approvals first, then oldest-first within same risk
            pending_records = approval_model.search(
                [("status", "=", "pending")],
                order="risk desc, create_date asc",
                limit=max_approvals,
            )
            for rec in pending_records:
                top_approvals.append(serialize_approval_request(rec, include_plan=True))
                # Extract (model, id) pairs from write operations so we can inspect targets
                ops = parse_logged_json(rec.normalized_operations_json) or []
                for op in ops:
                    if not isinstance(op, dict):
                        continue
                    if op.get("operation") != "write":
                        continue
                    model_name = op.get("model", "")
                    ids = op.get("ids") or []
                    for record_id in (ids if isinstance(ids, list) else [ids]):
                        try:
                            approval_entities.append({"model": model_name, "id": int(record_id)})
                        except (TypeError, ValueError):
                            pass

        # ── Entity summaries for approval-targeted records (deduped, up to 10) ──
        seen_keys = set()
        deduped = []
        for ent in approval_entities:
            key = (ent["model"], ent["id"])
            if key not in seen_keys:
                seen_keys.add(key)
                deduped.append(ent)
        deduped = deduped[:10]

        entity_results = []
        for ent in deduped:
            ent_model = ent["model"]
            ent_id = ent["id"]
            if not model_exists(ent_model):
                entity_results.append({
                    "ok": False,
                    "model": ent_model,
                    "id": ent_id,
                    "error": "model_not_found",
                })
                continue
            try:
                ent_model_obj = request.env[ent_model].sudo()
                avail_fields = ent_model_obj.fields_get(attributes=["type", "string"])
            except Exception as exc:
                entity_results.append({
                    "ok": False,
                    "model": ent_model,
                    "id": ent_id,
                    "error": str(exc),
                })
                continue
            config = ENTITY_SUMMARY_CONFIG.get(ent_model, {})
            key_fields = list(config.get("key_fields", ["name"]))
            fields_to_fetch = []
            for f in key_fields:
                if f in avail_fields and f not in fields_to_fetch:
                    fields_to_fetch.append(f)
            for auto in ("id", "write_date", "create_date"):
                if auto in avail_fields and auto not in fields_to_fetch:
                    fields_to_fetch.append(auto)
            try:
                recs = ent_model_obj.search_read([("id", "=", ent_id)], fields=fields_to_fetch, limit=1)
            except Exception as exc:
                entity_results.append({
                    "ok": False,
                    "model": ent_model,
                    "id": ent_id,
                    "error": str(exc),
                })
                continue
            if not recs:
                entity_results.append({
                    "ok": False,
                    "model": ent_model,
                    "id": ent_id,
                    "error": "not_found",
                })
                continue
            relations = []
            for rel in config.get("relations", []):
                rel_model = rel["model"]
                if not model_exists(rel_model):
                    continue
                try:
                    domain = [(rel["field"], "=", ent_id)] + list(rel.get("extra_domain") or [])
                    count = request.env[rel_model].sudo().search_count(domain)
                    relations.append({"model": rel_model, "label": rel["label"], "count": count})
                except Exception:
                    pass
            entity_results.append({
                "ok": True,
                "model": ent_model,
                "id": ent_id,
                "entity_label": config.get("label", ent_model),
                "record": jsonable(recs[0]),
                "relations": relations,
                "action_hints": config.get("action_hints", []),
            })

        return json_response({
            "ok": True,
            "database": getattr(request.env.cr, "dbname", None),
            "as_of": as_of,
            "next_since": as_of,
            "period": period,
            "company_scope": company_scope["report"],
            "capabilities": capabilities,
            "snapshot": snapshot,
            "events": events,
            "headline": headline,
            "briefing": briefing,
            "alerts": alerts,
            "recommendations": recommendations,
            "top_approvals": top_approvals,
            "top_approval_entities": entity_results,
            "agent_hint": (
                "One-shot session primer — replaces agent_context + agent_digest + "
                "approval_requests + batch_entity_summary in a single call. "
                "Read 'headline' for the business situation, 'alerts' for ranked issues, "
                "'recommendations' for suggested next steps. "
                "'top_approvals' lists pending approval requests with their full operation plans; "
                "route the high-risk ones to a human operator before calling execute_plan. "
                "'top_approval_entities' gives the current Odoo state of records targeted by "
                "those write operations — confirm they still match the plan before approving. "
                "Pass 'since': <next_since> on the next call for incremental event updates."
            ),
        })

    @http.route(
        "/agentic/v1/watchlist",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def watchlist(self, **_kwargs):
        """Persistent record-change subscriptions for agent loops.

        POST body — ``action`` (required) selects the operation:

        ``subscribe``:
            - ``model`` (required): Odoo model name or entity alias.
            - ``id`` (required): integer record ID to watch.
            - ``label`` (optional): human label for this watch.
            - ``fields`` (optional): list of field names to fetch on hit.
            - ``company_id`` / ``all_companies`` (optional): same company-scoping
              contract as ``entity_summary``. When the resolved model carries
              ``company_id``, subscribing to a record belonging to a different
              company reports ``not_found`` rather than creating the watch.
            Returns ``watch_id`` for use with ``unsubscribe``.

        ``unsubscribe``:
            - ``watch_id`` (required): integer ID returned by ``subscribe``.
            Sets the subscription to expired.

        ``list``:
            - ``label_contains`` (optional): case-insensitive substring match
              against each watch's ``label`` (same ``ilike`` idiom as
              ``approval_requests``' ``goal_contains``), for agents scanning a
              large watchlist for a specific subscription by name.
            Returns all active watchlist subscriptions with metadata.

        ``check``:
            - ``since`` (optional): ISO-8601 timestamp override (default: each watch's
              ``last_checked_at``, or the watch ``create_date`` if never checked).
            - ``company_id`` / ``all_companies`` (optional): same company-scoping
              contract as ``entity_summary``. Applied per watch when the watched
              model carries ``company_id``; a watch whose record has since moved
              out of scope reports as inaccessible (same as a deleted record)
              rather than returning its data in ``hits``.
            Reads ``write_date`` for every active watched record. If
            ``write_date > last_checked_at`` the record is a *hit*. Updates
            ``last_checked_at`` to now for each watch that was readable, and
            increments ``triggered_count`` for hits. Returns ``hits`` (changed)
            and ``unchanged`` counts.
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()
        if not isinstance(payload, dict):
            return json_error("invalid_body", "POST body must be a JSON object.", 400)

        action = (payload.get("action") or "").strip().lower()
        if action not in ("subscribe", "unsubscribe", "list", "check"):
            return json_error(
                "invalid_action",
                "Provide 'action': subscribe | unsubscribe | list | check.",
                400,
            )

        if not model_exists("agentic.watchlist") or not table_exists("agentic_watchlist"):
            return json_error(
                "watchlist_unavailable",
                "agentic.watchlist model not found. Run module upgrade.",
                503,
            )

        WL = request.env["agentic.watchlist"].sudo()
        now_str = odoo_fields.Datetime.to_string(odoo_fields.Datetime.now())

        # ── subscribe ─────────────────────────────────────────────────────────
        if action == "subscribe":
            raw_model = required_string(payload, "model")
            if not raw_model:
                return json_error("model_required", "Provide 'model' (Odoo model name or alias).", 400)
            model_name = ENTITY_SUMMARY_ALIASES.get(raw_model.lower().strip(), raw_model.strip())

            raw_id = payload.get("id")
            try:
                record_id = int(raw_id)
            except (TypeError, ValueError):
                return json_error("id_required", "Provide an integer 'id' for the record to watch.", 400)

            company_scope = resolve_company_scope(payload)
            if company_scope["error"]:
                return company_scope["error"]
            company_domain_clause = company_scope["domain_clause"]
            if company_domain_clause and model_exists(model_name):
                try:
                    available_fields = request.env[model_name].sudo().fields_get(attributes=["type"])
                except Exception:
                    available_fields = {}
                if "company_id" in available_fields:
                    scoped_domain = list(company_domain_clause) + [("id", "=", record_id)]
                    try:
                        in_scope = bool(request.env[model_name].sudo().search_count(scoped_domain))
                    except Exception as exc:
                        return json_error("company_scope_check_failed", str(exc), 500)
                    if not in_scope:
                        return json_error("not_found", f"No {model_name} record with id={record_id}.", 404)

            label = payload.get("label") or f"Watch {model_name}#{record_id}"
            raw_fields = payload.get("fields")
            watched_fields_str = ""
            if isinstance(raw_fields, list):
                watched_fields_str = ",".join(str(f).strip() for f in raw_fields if f)
            elif isinstance(raw_fields, str):
                watched_fields_str = raw_fields.strip()

            watch = WL.create({
                "name": label,
                "watched_model": model_name,
                "watched_id": record_id,
                "watched_fields": watched_fields_str or False,
                "state": "active",
                "last_checked_at": False,
                "triggered_count": 0,
            })
            return json_response({
                "ok": True,
                "action": "subscribe",
                "watch_id": watch.id,
                "label": label,
                "watched_model": model_name,
                "watched_id": record_id,
                "watched_fields": watched_fields_str or None,
            })

        # ── unsubscribe ───────────────────────────────────────────────────────
        if action == "unsubscribe":
            raw_wid = payload.get("watch_id")
            try:
                watch_id = int(raw_wid)
            except (TypeError, ValueError):
                return json_error("watch_id_required", "Provide an integer 'watch_id'.", 400)
            watch = WL.browse(watch_id)
            if not watch.exists():
                return json_error("not_found", f"No watchlist entry with id={watch_id}.", 404)
            watch.write({"state": "expired"})
            return json_response({
                "ok": True,
                "action": "unsubscribe",
                "watch_id": watch_id,
                "label": watch.name,
            })

        # ── list ──────────────────────────────────────────────────────────────
        if action == "list":
            list_domain = [("state", "=", "active")]
            label_contains = required_string(payload, "label_contains")
            if label_contains:
                list_domain.append(("name", "ilike", label_contains))
            active = WL.search(list_domain, order="id asc")
            watches = []
            for w in active:
                watches.append({
                    "watch_id": w.id,
                    "label": w.name,
                    "watched_model": w.watched_model,
                    "watched_id": w.watched_id,
                    "watched_fields": w.watched_fields or None,
                    "last_checked_at": str(w.last_checked_at) if w.last_checked_at else None,
                    "triggered_count": w.triggered_count,
                    "created_at": str(w.create_date) if w.create_date else None,
                })
            return json_response({
                "ok": True,
                "action": "list",
                "count": len(watches),
                "watches": watches,
            })

        # ── check ─────────────────────────────────────────────────────────────
        # action == "check"
        global_since = None
        raw_since = payload.get("since")
        if raw_since:
            try:
                import datetime as _dt
                global_since = _dt.datetime.fromisoformat(
                    str(raw_since).replace("Z", "+00:00")
                ).replace(tzinfo=None)
            except ValueError:
                return json_error("invalid_since", "Provide 'since' as an ISO-8601 timestamp.", 400)

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]

        active = WL.search([("state", "=", "active")], order="id asc")
        hits = []
        unchanged = 0
        errors = []

        for w in active:
            # Determine the cutoff for this watch
            if global_since is not None:
                cutoff = global_since
            elif w.last_checked_at:
                cutoff = w.last_checked_at
            else:
                cutoff = w.create_date  # first check: anything newer than subscription

            # Try to read the watched record
            try:
                if not model_exists(w.watched_model):
                    errors.append({
                        "watch_id": w.id,
                        "error": f"model {w.watched_model!r} not available",
                    })
                    continue

                extra_fields = []
                if w.watched_fields:
                    extra_fields = [f.strip() for f in w.watched_fields.split(",") if f.strip()]

                read_fields = list({"id", "write_date", "display_name"} | set(extra_fields))
                watched_domain = [("id", "=", w.watched_id)]
                if company_domain_clause:
                    try:
                        watched_model_fields = request.env[w.watched_model].sudo().fields_get(attributes=["type"])
                    except Exception:
                        watched_model_fields = {}
                    if "company_id" in watched_model_fields:
                        watched_domain = list(company_domain_clause) + watched_domain
                try:
                    recs = request.env[w.watched_model].sudo().search_read(
                        watched_domain, fields=read_fields, limit=1
                    )
                except Exception:
                    recs = []

                if not recs:
                    errors.append({
                        "watch_id": w.id,
                        "error": f"{w.watched_model}#{w.watched_id} not found or inaccessible",
                    })
                    continue

                rec = recs[0]
                write_date = rec.get("write_date")
                changed = False
                if write_date and cutoff:
                    # write_date may be a datetime object or string from Odoo ORM
                    if hasattr(write_date, "replace"):
                        wd = write_date
                    else:
                        import datetime as _dt2
                        try:
                            wd = _dt2.datetime.fromisoformat(str(write_date).replace("Z", "+00:00")).replace(tzinfo=None)
                        except ValueError:
                            wd = None
                    if wd and wd > cutoff:
                        changed = True
                elif write_date and not cutoff:
                    # Never checked before — treat any write as a hit
                    changed = True

                # Update last_checked_at unconditionally; bump triggered_count on hit
                update_vals = {"last_checked_at": now_str}
                if changed:
                    update_vals["triggered_count"] = w.triggered_count + 1
                w.write(update_vals)

                if changed:
                    hit_entry = {
                        "watch_id": w.id,
                        "label": w.name,
                        "watched_model": w.watched_model,
                        "watched_id": w.watched_id,
                        "write_date": str(write_date) if write_date else None,
                        "cutoff": str(cutoff) if cutoff else None,
                        "record": {k: jsonable(v) for k, v in rec.items()},
                    }
                    hits.append(hit_entry)
                else:
                    unchanged += 1

            except Exception as exc:
                errors.append({"watch_id": w.id, "error": str(exc)})

        return json_response({
            "ok": True,
            "action": "check",
            "checked_at": now_str,
            "hit_count": len(hits),
            "unchanged_count": unchanged,
            "error_count": len(errors),
            "hits": hits,
            "errors": errors,
        })

    @http.route(
        "/agentic/v1/entity_timeline",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def entity_timeline(self, **_kwargs):
        """Ordered API-layer event history for a single Odoo record.

        POST body:
        - ``model`` (required): Odoo model name or entity alias (same aliases as entity_summary).
        - ``id`` (required): integer record ID.
        - ``limit`` (optional): max entries to return (default 20, max 100).
        - ``since`` (optional): ISO-8601 timestamp — only events at or after this time.
        - ``until`` (optional): ISO-8601 timestamp — only events at or before this time.
        - ``include_payloads`` (optional): bool — include raw payload/response JSON in each entry.
        - ``company_id`` / ``all_companies`` (optional): same company-scoping contract as
          ``entity_summary``. When the resolved model carries ``company_id``, a record
          belonging to a different company reports ``not_found`` rather than leaking its
          audit-log timeline.

        Source: ``agentic.request.log``. Covers API-layer activity only (not Odoo UI changes).
        """
        auth_error = require_api_key()
        if auth_error:
            return auth_error

        profile_error = enforce_profile("search_read")
        if profile_error:
            return profile_error

        payload = read_json()
        if not isinstance(payload, dict):
            return json_error("invalid_body", "POST body must be a JSON object.", 400)

        raw_model = required_string(payload, "model")
        if not raw_model:
            return json_error("model_required", "Provide a 'model' string or alias (e.g. 'sale.order', 'invoice').", 400)

        model_name = ENTITY_SUMMARY_ALIASES.get(raw_model.lower().strip(), raw_model.strip())

        raw_id = payload.get("id")
        try:
            record_id = int(raw_id)
        except (TypeError, ValueError):
            return json_error("id_required", "Provide an integer 'id' for the record.", 400)

        raw_limit = payload.get("limit", 20)
        try:
            limit = max(1, min(100, int(raw_limit)))
        except (TypeError, ValueError):
            limit = 20

        include_payloads = bool(payload.get("include_payloads", False))

        company_scope = resolve_company_scope(payload)
        if company_scope["error"]:
            return company_scope["error"]
        company_domain_clause = company_scope["domain_clause"]
        entity_company_scoped = False
        if company_domain_clause and model_exists(model_name):
            try:
                available_fields = request.env[model_name].sudo().fields_get(attributes=["type"])
            except Exception:
                available_fields = {}
            if "company_id" in available_fields:
                entity_company_scoped = True
                scoped_domain = list(company_domain_clause) + [("id", "=", record_id)]
                try:
                    in_scope = bool(request.env[model_name].sudo().search_count(scoped_domain))
                except Exception as exc:
                    return json_error("company_scope_check_failed", str(exc), 500)
                if not in_scope:
                    return json_error("not_found", f"No {model_name} record with id={record_id}.", 404)

        if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
            return json_error("audit_log_unavailable", "The agentic.request.log model is not installed yet.", 503)

        domain = [("model_name", "=", model_name)]
        since_str = required_string(payload, "since")
        until_str = required_string(payload, "until")
        if since_str:
            domain.append(("create_date", ">=", since_str))
        if until_str:
            domain.append(("create_date", "<=", until_str))

        # Fetch a wider window of model-scoped logs and filter client-side to
        # entries that reference this specific record_id in their payload or response.
        internal_limit = min(500, limit * 20)
        try:
            logs = request.env["agentic.request.log"].sudo().search(
                domain,
                limit=internal_limit,
                order="create_date desc, id desc",
            )
            total_model_logs = request.env["agentic.request.log"].sudo().search_count(domain)
        except Exception as exc:
            return json_error("audit_query_failed", str(exc), 500)

        entity_label = ENTITY_SUMMARY_CONFIG.get(model_name, {}).get("label", model_name)

        timeline = []
        for log in logs:
            if len(timeline) >= limit:
                break
            entry = _entity_timeline_parse_log(log, record_id, include_payloads)
            if entry is not None:
                timeline.append(entry)

        return json_response({
            "ok": True,
            "model": model_name,
            "id": record_id,
            "entity_label": entity_label,
            "timeline": timeline,
            "returned": len(timeline),
            "limit": limit,
            "total_model_api_events": total_model_logs,
            "source": "agentic.request.log",
            "note": "API-layer history only. Odoo UI changes or direct DB writes are not captured here.",
            "company_scope": company_scope["report"],
            "company_scoped": entity_company_scoped,
        })


def _entity_timeline_parse_log(log, record_id, include_payloads):
    """Return a timeline entry dict if this log entry references record_id, else None."""
    try:
        payload_data = json.loads(log.payload_json or "{}")
    except (ValueError, TypeError):
        payload_data = {}
    try:
        response_data = json.loads(log.response_json or "{}")
    except (ValueError, TypeError):
        response_data = {}

    matched = _entity_timeline_id_in_payload(payload_data, record_id) or \
              _entity_timeline_id_in_response(response_data, record_id)

    if not matched:
        return None

    entry = {
        "id": log.id,
        "timestamp": jsonable(log.create_date),
        "endpoint": log.endpoint,
        "operation": log.operation,
        "ok": log.ok,
        "status_code": log.status_code,
        "authenticated": log.authenticated,
        "summary": _entity_timeline_summary(log, payload_data, response_data),
        "approval_reference": _entity_timeline_extract_approval_ref(payload_data, response_data),
    }
    if include_payloads:
        entry["payload"] = payload_data
        entry["response"] = response_data
    return entry


def _entity_timeline_id_in_payload(data, record_id):
    """True if the payload JSON references this record_id in a write/search context."""
    if not isinstance(data, dict):
        return False
    # Direct write: {"id": N, ...}
    if data.get("id") == record_id:
        return True
    # Multi-write: {"ids": [N, ...], ...}
    ids = data.get("ids")
    if isinstance(ids, list) and record_id in ids:
        return True
    # execute_plan operations list
    for op in data.get("operations") or []:
        if not isinstance(op, dict):
            continue
        if op.get("id") == record_id:
            return True
        op_ids = op.get("ids")
        if isinstance(op_ids, list) and record_id in op_ids:
            return True
    # Domain search: [("id", "=", N)] or [["id", "=", N]]
    domain = data.get("domain")
    if isinstance(domain, list):
        for clause in domain:
            if isinstance(clause, (list, tuple)) and len(clause) == 3:
                if clause[0] == "id" and clause[2] == record_id:
                    return True
    return False


def _entity_timeline_id_in_response(data, record_id):
    """True if the response JSON references this record_id (create result, write result, search result)."""
    if not isinstance(data, dict):
        return False
    # execute_plan rollback_hints / created_id / updated_ids
    for hint in data.get("rollback_hints") or []:
        if not isinstance(hint, dict):
            continue
        if hint.get("created_id") == record_id:
            return True
        if record_id in (hint.get("updated_ids") or []):
            return True
    # Direct create result: {"id": N}
    if data.get("id") == record_id:
        return True
    # search_read result: {"records": [{"id": N, ...}, ...]}
    for rec in data.get("records") or []:
        if isinstance(rec, dict) and rec.get("id") == record_id:
            return True
    # results list (execute_plan per-op results)
    for res in data.get("results") or []:
        if isinstance(res, dict):
            if res.get("id") == record_id:
                return True
            if record_id in (res.get("ids") or []):
                return True
    return False


def _entity_timeline_summary(log, payload_data, response_data):
    """One-line human summary for a timeline entry."""
    op = log.operation or ""
    endpoint = log.endpoint or ""
    short_ep = endpoint.split("/")[-1] if "/" in endpoint else endpoint
    if not log.ok:
        err = response_data.get("error_code") or log.error_code or "error"
        return f"Failed {op or short_ep}: {err}"
    if op == "create":
        return f"Record created via {short_ep}"
    if op == "write":
        written_fields = list((payload_data.get("values") or {}).keys())
        if written_fields:
            fields_str = ", ".join(written_fields[:4])
            if len(written_fields) > 4:
                fields_str += f" (+{len(written_fields) - 4} more)"
            return f"Fields updated via {short_ep}: {fields_str}"
        return f"Record updated via {short_ep}"
    if op == "search_read":
        return f"Record read via {short_ep}"
    if "execute_plan" in endpoint:
        ref = _entity_timeline_extract_approval_ref(payload_data, response_data)
        if ref:
            return f"Executed as part of approved plan {ref}"
        return "Executed as part of approved plan"
    return f"{op or short_ep} via {short_ep}"


def _entity_timeline_extract_approval_ref(payload_data, response_data):
    """Extract an AHR-... approval reference from payload or response if present."""
    for data in (payload_data, response_data):
        if not isinstance(data, dict):
            continue
        ref = data.get("approval_reference")
        if ref and str(ref).startswith("AHR-"):
            return ref
        plan = data.get("plan")
        if isinstance(plan, dict):
            ref = plan.get("approval_reference")
            if ref and str(ref).startswith("AHR-"):
                return ref
    return None


def _digest_alerts(metrics, approvals, delivery, inventory, cash, pipeline, revenue):
    """Build a list of ranked alerts from cockpit data, ordered critical → warning → info."""
    alerts = []

    # Critical: high-risk pending approvals
    hr = metrics.get("pending_high_risk_approval_count") or 0
    if hr > 0:
        alerts.append({
            "severity": "critical",
            "domain": "approvals",
            "title": f"{hr} high-risk agent action{'s' if hr > 1 else ''} awaiting human approval",
            "detail": f"{hr} pending approval request{'s' if hr > 1 else ''} with risk=high. An operator must review before execution can proceed.",
            "action_endpoint": "/agentic/v1/approval_requests",
        })

    # Critical: overdue deliveries
    overdue = metrics.get("overdue_delivery_count") or 0
    if overdue > 0:
        alerts.append({
            "severity": "critical",
            "domain": "delivery",
            "title": f"{overdue} overdue outgoing {'deliveries' if overdue > 1 else 'delivery'}",
            "detail": f"{overdue} outgoing stock picking{'s' if overdue > 1 else ''} scheduled in the past and not yet done. Customer commitments may be at risk.",
            "action_endpoint": "/agentic/v1/search_read",
        })

    # Critical: negative stock
    neg_stock = metrics.get("negative_stock_count") or 0
    if neg_stock > 0:
        alerts.append({
            "severity": "critical",
            "domain": "inventory",
            "title": f"{neg_stock} product location{'s' if neg_stock > 1 else ''} with negative stock",
            "detail": f"{neg_stock} stock quant{'s' if neg_stock > 1 else ''} below zero. May indicate missing receipts or data entry errors.",
            "action_endpoint": "/agentic/v1/search_read",
        })

    # Warning: non-high-risk pending approvals
    total_pending = metrics.get("pending_approval_count") or 0
    non_hr_pending = max(0, total_pending - hr)
    if non_hr_pending > 0:
        alerts.append({
            "severity": "warning",
            "domain": "approvals",
            "title": f"{non_hr_pending} agent action{'s' if non_hr_pending > 1 else ''} pending approval (medium/low risk)",
            "detail": f"{non_hr_pending} pending approval request{'s' if non_hr_pending > 1 else ''} at non-high risk. Review when convenient.",
            "action_endpoint": "/agentic/v1/approval_requests",
        })

    # Warning: open receivables
    recv = metrics.get("open_receivables_count") or 0
    if recv > 0:
        alerts.append({
            "severity": "warning",
            "domain": "cash",
            "title": f"{recv} open customer invoice{'s' if recv > 1 else ''} (receivables)",
            "detail": f"{recv} unpaid customer invoice{'s' if recv > 1 else ''} outstanding. Monitor for overdue payments.",
            "action_endpoint": "/agentic/v1/search_read",
        })

    # Warning: open payables
    pay = metrics.get("open_payables_count") or 0
    if pay > 0:
        alerts.append({
            "severity": "warning",
            "domain": "cash",
            "title": f"{pay} open vendor invoice{'s' if pay > 1 else ''} (payables)",
            "detail": f"{pay} unpaid vendor bill{'s' if pay > 1 else ''} outstanding. Ensure payment terms are met.",
            "action_endpoint": "/agentic/v1/search_read",
        })

    # Info: pipeline opportunities
    pipe_count = metrics.get("pipeline_open_count") or 0
    if pipe_count > 0:
        alerts.append({
            "severity": "info",
            "domain": "pipeline",
            "title": f"{pipe_count} open CRM opportunit{'ies' if pipe_count > 1 else 'y'} in pipeline",
            "detail": f"{pipe_count} open opportunit{'ies' if pipe_count > 1 else 'y'} available for agent-assisted follow-up or prioritization.",
            "action_endpoint": "/agentic/v1/business_cockpit",
        })

    # Info: no revenue yet
    rev_count = metrics.get("confirmed_revenue_count") or 0
    if rev_count == 0 and revenue.get("available"):
        alerts.append({
            "severity": "info",
            "domain": "revenue",
            "title": "No confirmed sale orders found",
            "detail": "CRM pipeline or quotations may exist but no confirmed sale orders yet contribute to revenue.",
            "action_endpoint": "/agentic/v1/business_cockpit",
        })

    return alerts


def _digest_recommendations(alerts, metrics):
    """Derive ranked recommended next actions from the alerts list."""
    recs = []
    seen_domains = set()

    for alert in alerts:
        domain = alert["domain"]
        if domain in seen_domains:
            continue
        seen_domains.add(domain)

        if domain == "approvals" and alert["severity"] == "critical":
            recs.append({
                "priority": 1,
                "domain": "approvals",
                "action": "Review and approve or reject pending high-risk agent actions via /agentic/v1/approval_requests or the Odoo Approvals menu.",
                "endpoint": "/agentic/v1/approval_requests",
            })
        elif domain == "delivery":
            recs.append({
                "priority": 2,
                "domain": "delivery",
                "action": "Investigate overdue outgoing deliveries. Query stock.picking with state in ('confirmed','assigned') and scheduled_date < now to identify backlogged shipments.",
                "endpoint": "/agentic/v1/search_read",
            })
        elif domain == "inventory":
            recs.append({
                "priority": 3,
                "domain": "inventory",
                "action": "Audit negative stock quants via search_read on stock.quant with qty < 0. Check for missing receipts or data entry issues.",
                "endpoint": "/agentic/v1/search_read",
            })
        elif domain == "cash" and alert["severity"] == "warning":
            recs.append({
                "priority": 4,
                "domain": "cash",
                "action": "Review open receivables and payables via business_cockpit. Follow up with customers on overdue invoices or plan vendor payments.",
                "endpoint": "/agentic/v1/business_cockpit",
            })
        elif domain == "pipeline":
            recs.append({
                "priority": 5,
                "domain": "pipeline",
                "action": "Use action_plan to draft an opportunity follow-up workflow. Prioritize by weighted revenue via business_cockpit pipeline metrics.",
                "endpoint": "/agentic/v1/action_plan",
            })

    recs.sort(key=lambda r: r["priority"])
    return recs


def _agent_context_approvals():
    """Return a compact pending-approvals block for agent_context."""
    if not model_exists("agentic.approval.request") or not table_exists("agentic_approval_request"):
        return {"available": False}
    model = request.env["agentic.approval.request"].sudo()
    pending = model.search_read(
        [("status", "=", "pending")],
        fields=["approval_reference", "risk", "goal", "create_date"],
        order="create_date desc",
        limit=5,
    )
    high_risk_count = model.search_count([("status", "=", "pending"), ("risk", "=", "high")])
    return {
        "available": True,
        "pending_count": model.search_count([("status", "=", "pending")]),
        "pending_high_risk_count": high_risk_count,
        "pending": pending,
    }


def _addon_version():
    """Read the installed addon version from the manifest."""
    try:
        manifest_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "__manifest__.py"
        )
        with open(manifest_path) as f:
            manifest = {}
            exec(compile(f.read(), manifest_path, "exec"), manifest)  # noqa: S102
        return manifest.get("version", "unknown")
    except Exception:
        return "unknown"


def parse_api_key_map():
    """Parse AGENTIC_HEADLESS_API_KEYS into a ``{token: profile_name}`` dict.

    Format: ``KEY1:profile,KEY2:profile,...``
    Returns an empty dict when the env var is absent or empty (legacy mode).
    """
    raw = os.getenv("AGENTIC_HEADLESS_API_KEYS", "").strip()
    if not raw:
        return {}
    result = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if ":" not in entry:
            continue
        token, profile = entry.split(":", 1)
        token, profile = token.strip(), profile.strip().lower()
        if token and profile:
            result[token] = profile
    return result


def parse_company_allowlist_map():
    """Parse AGENTIC_HEADLESS_COMPANY_ALLOWLIST into a ``{token: allowed}`` dict.

    Format: ``KEY1:1|2,KEY2:*,KEY3:3`` — comma separates per-key entries
    (mirrors AGENTIC_HEADLESS_API_KEYS), pipe separates multiple company ids
    within one key's allowlist. ``*`` means the key may target any company,
    including ``all_companies: true``. Returns an empty dict when the env
    var is absent or empty, meaning no caller is restricted (back-compat:
    the feature is entirely opt-in).

    AH-0178: closes the "no profile-level company allowlist" gap named in
    AH-0177's multi_company_readiness rewrite — a bearer token can now be
    locked to a fixed set of companies it may request via `company_id` or
    `all_companies`, independent of which permission profile it is bound to.
    """
    raw = os.getenv("AGENTIC_HEADLESS_COMPANY_ALLOWLIST", "").strip()
    if not raw:
        return {}
    result = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if ":" not in entry:
            continue
        token, allowed_raw = entry.split(":", 1)
        token, allowed_raw = token.strip(), allowed_raw.strip()
        if not token or not allowed_raw:
            continue
        if allowed_raw == "*":
            result[token] = "*"
            continue
        ids = set()
        for piece in allowed_raw.split("|"):
            piece = piece.strip()
            if not piece:
                continue
            try:
                ids.add(int(piece))
            except ValueError:
                continue
        if ids:
            result[token] = ids
    return result


def request_bearer_token():
    """Return the bearer token presented on this request, or '' if absent."""
    header = request.httprequest.headers.get("Authorization", "")
    return header.removeprefix("Bearer ").strip()


def company_allowlist_for_request():
    """Return (configured, allowed) for the token on this request.

    ``configured`` is True when AGENTIC_HEADLESS_COMPANY_ALLOWLIST has at
    least one entry (the feature is in use at all). ``allowed`` is ``"*"``
    (any company), a ``set`` of allowed company ids, or ``None`` when this
    specific token has no entry in the map (defaults to unrestricted, same
    as when the feature is off entirely — an allowlist only narrows tokens
    it explicitly names).
    """
    allowlist_map = parse_company_allowlist_map()
    if not allowlist_map:
        return False, None
    token = request_bearer_token()
    return True, allowlist_map.get(token)


def require_api_key():
    """Authenticate the request bearer token.

    Multi-key mode (AGENTIC_HEADLESS_API_KEYS=k1:executive,k2:ops,...):
      The presented token must appear in the key map and its bound profile
      must be a known permission profile.  The X-Agentic-Profile header is
      ignored — the profile is locked to the key.

    Legacy single-key mode (AGENTIC_HEADLESS_API_KEY=<secret>):
      The presented token is compared against the single key.  The active
      profile is then selected via X-Agentic-Profile / env / default.
    """
    header = request.httprequest.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ").strip()

    key_map = parse_api_key_map()
    if key_map:
        if not token or token not in key_map:
            return json_error("unauthorized", "Invalid or missing bearer token.", 401)
        bound_profile = key_map[token]
        if bound_profile not in PERMISSION_PROFILES:
            known = ", ".join(sorted(PERMISSION_PROFILES))
            return json_error(
                "unknown_profile",
                f"API key is bound to unknown profile '{bound_profile}'. Known profiles: {known}.",
                503,
            )
        return None

    expected = os.getenv("AGENTIC_HEADLESS_API_KEY", "").strip()
    if not expected:
        return json_error(
            "api_key_not_configured",
            "Set AGENTIC_HEADLESS_API_KEY or AGENTIC_HEADLESS_API_KEYS before enabling the agentic API.",
            503,
        )
    if token != expected:
        return json_error("unauthorized", "Invalid or missing bearer token.", 401)
    return None


def resolve_active_profile():
    """Resolve the permission profile for this request.

    Returns ``(name, profile_dict, error_response)``.  ``error_response`` is a
    JSON 403/503 response when the profile cannot be resolved; otherwise None.

    In multi-key mode the profile is locked to the API key presented; the
    X-Agentic-Profile header is ignored so callers cannot self-escalate.
    In legacy single-key mode the header / env / default precedence applies.
    """
    key_map = parse_api_key_map()
    if key_map:
        header = request.httprequest.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        name = key_map.get(token, DEFAULT_PROFILE)
    else:
        name = (
            request.httprequest.headers.get("X-Agentic-Profile")
            or os.getenv("AGENTIC_HEADLESS_PROFILE")
            or DEFAULT_PROFILE
        ).strip().lower()

    profile = PERMISSION_PROFILES.get(name)
    if not profile:
        known = ", ".join(sorted(PERMISSION_PROFILES))
        return name, None, json_error(
            "unknown_profile",
            f"Unknown permission profile '{name}'. Known profiles: {known}.",
            403,
        )
    return name, profile, None


def enforce_profile(operation_name, financial=False):
    """Authorize an operation against the active permission profile.

    Returns a JSON 403 ``Response`` when the active profile may not run the
    operation (or touch financial models), otherwise ``None``.
    """
    name, profile, error = resolve_active_profile()
    if error:
        return error
    operations = profile["operations"]
    if operations != "*" and operation_name not in operations:
        return json_error(
            "operation_not_permitted_for_profile",
            f"Permission profile '{name}' ({profile['label']}) may not use operation '{operation_name}'.",
            403,
        )
    if financial and not profile["allow_financial"]:
        return json_error(
            "financial_not_permitted_for_profile",
            f"Permission profile '{name}' ({profile['label']}) may not operate on financial/accounting models.",
            403,
        )
    return None


def profile_directory():
    """Serialize all permission profiles for discovery responses."""
    directory = []
    for name, profile in PERMISSION_PROFILES.items():
        operations = profile["operations"]
        directory.append({
            "name": name,
            "label": profile["label"],
            "description": profile["description"],
            "allowed_operations": "*" if operations == "*" else sorted(operations),
            "allow_financial": profile["allow_financial"],
        })
    return directory


def active_profile_name():
    key_map = parse_api_key_map()
    if key_map:
        header = request.httprequest.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        return key_map.get(token, DEFAULT_PROFILE)
    return (
        request.httprequest.headers.get("X-Agentic-Profile")
        or os.getenv("AGENTIC_HEADLESS_PROFILE")
        or DEFAULT_PROFILE
    ).strip().lower()


def read_json():
    raw = request.httprequest.get_data(as_text=True) or "{}"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def required_string(payload, key):
    value = payload.get(key)
    return value.strip() if isinstance(value, str) else ""


def get_model(model_name):
    if not model_name:
        return json_error("missing_model", "Expected JSON field 'model'.", 400)
    if model_name not in request.env.registry.models:
        return json_error("unknown_model", f"Unknown model: {model_name}", 404)
    return request.env[model_name].sudo().with_context(agentic_headless=True)


def model_exists(model_name):
    return model_name in request.env.registry.models


def installed_modules():
    if not model_exists("ir.module.module"):
        return []
    modules = request.env["ir.module.module"].sudo().search_read(
        domain=[("state", "=", "installed")],
        fields=["name"],
        order="name",
        limit=500,
    )
    return [item["name"] for item in modules]


def company_snapshot():
    if not model_exists("res.company"):
        return None
    company = request.env.company.sudo()
    return {
        "id": company.id,
        "name": company.name,
        "currency": company.currency_id.name if company.currency_id else None,
        "country": company.country_id.name if company.country_id else None,
    }


def model_snapshot(model_name, domain_name, requested_fields, sample_limit, company_domain_clause=None):
    if not model_exists(model_name):
        return {
            "model": model_name,
            "domain": domain_name,
            "available": False,
            "count": 0,
            "sample": [],
            "company_scoped": False,
        }

    model = request.env[model_name].sudo().with_context(agentic_headless=True)
    fields = available_fields(model, requested_fields)
    company_scoped = bool(company_domain_clause) and "company_id" in model._fields
    domain = list(company_domain_clause) if company_scoped else []
    count = model.search_count(domain)
    sample = []
    if fields and count:
        sample = model.search_read(
            domain=domain,
            fields=fields,
            limit=sample_limit,
            order=default_order(model),
        )
    return {
        "model": model_name,
        "domain": domain_name,
        "available": True,
        "count": count,
        "fields": fields,
        "sample": sample,
        "company_scoped": company_scoped,
    }


COMPANY_SCOPED_READ_ENDPOINTS = [
    "business_snapshot",
    "business_events",
    "business_cockpit",
    "audit_logs",
    "audit_query",
    "agent_context",
    "agent_digest",
    "nl_search",
    "entity_summary",
    "batch_entity_summary",
    "context_primer",
    "entity_timeline",
    "events_stream",
    "watchlist",
    "approval_requests",
    "diff_summary",
]
"""Endpoints that call `resolve_company_scope(payload)` and so accept an
explicit `company_id` (or `all_companies: true`) to control which company's
records a read response covers. Kept as an explicit list (rather than
introspecting the controller at runtime) so `multi_company_readiness` and its
tests have one canonical, human-reviewable source of truth to update whenever
a new comprehension endpoint adopts company scoping — mirrors how
`ERP_MODEL_CATALOG` is a hand-maintained list rather than a model registry
scan. AH-0177: `multi_company_readiness` used to claim none of these
endpoints existed; this list is what keeps that diagnostic honest."""


def mint_company_cursor(company_id, all_companies, token, ttl_seconds=COMPANY_CURSOR_TTL_SECONDS):
    """Mint an opaque, short-lived cursor binding a resolved company scope to
    the bearer token that requested it (AH-0179, switch_company).

    The cursor is stateless: it is signed with HMAC-SHA256 keyed on the
    presented bearer token, so no server-side storage is needed and it can
    only be replayed by the same token that minted it. Format before base64:
    ``<company_id or ALL>:<expires_at_epoch>:<signature_hex>``.
    """
    expires_at = int(time.time()) + int(ttl_seconds)
    scope_value = "ALL" if all_companies else str(company_id)
    message = f"{scope_value}:{expires_at}"
    signature = hmac.new(token.encode(), message.encode(), hashlib.sha256).hexdigest()[:32]
    raw = f"{message}:{signature}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def verify_company_cursor(cursor, token):
    """Verify a cursor minted by mint_company_cursor().

    Returns a dict: ``{"ok": True, "company_id": int|None, "all_companies": bool}``
    on success, or ``{"ok": False, "code": "...", "message": "..."}`` on failure
    (malformed, bad signature, wrong token, or expired).
    """
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        scope_value, expires_at_raw, signature = raw.rsplit(":", 2)
        expires_at = int(expires_at_raw)
    except (ValueError, TypeError, UnicodeDecodeError):
        return {"ok": False, "code": "invalid_company_cursor", "message": "Malformed company_cursor."}

    message = f"{scope_value}:{expires_at}"
    expected_signature = hmac.new(token.encode(), message.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(signature, expected_signature):
        return {
            "ok": False,
            "code": "invalid_company_cursor",
            "message": "company_cursor signature does not match the presented bearer token.",
        }
    if int(time.time()) > expires_at:
        return {"ok": False, "code": "expired_company_cursor", "message": "company_cursor has expired."}

    if scope_value == "ALL":
        return {"ok": True, "company_id": None, "all_companies": True}
    try:
        return {"ok": True, "company_id": int(scope_value), "all_companies": False}
    except ValueError:
        return {"ok": False, "code": "invalid_company_cursor", "message": "Malformed company_cursor."}


def resolve_company_scope(payload):
    """Resolve the company_id domain scope for a comprehension endpoint.

    Defaults to scoping tracked ERP models to the caller's active company
    (request.env.company.id) so a real multi-company install does not
    silently aggregate counts across every company. Accepts an explicit
    `company_id` to inspect a different company, or `all_companies: true`
    to opt out of scoping entirely (diagnostic/back-compat escape hatch).

    Originated in AH-0139 as `resolve_snapshot_company_scope` (business_snapshot
    only); generalized in AH-0140 so `business_events` can reuse the same
    domain-clause + report shape instead of duplicating this logic, per the
    AH-0139 follow-up ("extract into a shared helper once a second endpoint
    needs it"). Any endpoint scoping models by company_id should call this.

    AH-0179: also accepts `company_cursor`, a short-lived signed value minted
    by `/agentic/v1/switch_company`, as an alternative to repeating
    `company_id`/`all_companies` on every call. When present it takes
    precedence over an explicit `company_id` in the same payload (ambiguous
    combinations are rejected rather than silently picking one). The decoded
    scope still runs through the same allowlist/validation path below, so a
    cursor can never grant more access than passing company_id directly
    would have at call time.
    """
    cursor_raw = payload.get("company_cursor")
    if cursor_raw:
        if payload.get("company_id") not in (None, "", False):
            return {
                "domain_clause": None,
                "error": json_error(
                    "ambiguous_company_scope",
                    "Send either 'company_cursor' or 'company_id', not both.",
                    400,
                ),
                "report": {"scoped": False, "company_id": None, "reason": "company_cursor and company_id both set"},
            }
        verified = verify_company_cursor(cursor_raw, request_bearer_token())
        if not verified["ok"]:
            return {
                "domain_clause": None,
                "error": json_error(verified["code"], verified["message"], 400),
                "report": {"scoped": False, "company_id": None, "reason": verified["code"]},
            }
        payload = dict(payload)
        payload.pop("company_cursor", None)
        if verified["all_companies"]:
            payload["all_companies"] = True
        else:
            payload["company_id"] = verified["company_id"]

    _allowlist_configured, _caller_allowed = company_allowlist_for_request()

    if payload.get("all_companies"):
        if _caller_allowed is not None and _caller_allowed != "*":
            return {
                "domain_clause": None,
                "error": json_error(
                    "company_not_allowed",
                    "This API key's company allowlist does not permit all_companies: true.",
                    403,
                ),
                "report": {
                    "scoped": False,
                    "company_id": None,
                    "reason": "all_companies denied by company allowlist",
                },
            }
        return {
            "domain_clause": None,
            "error": None,
            "report": {
                "scoped": False,
                "company_id": None,
                "reason": "all_companies=true requested",
            },
        }

    # AH-0158: an explicitly requested company_id used to be trusted verbatim.
    # A garbage or unknown id produced a perfectly well-formed domain clause
    # (`company_id in (False, 999)`) that matched only company-shared records,
    # so the caller got an authoritative-looking, mostly-empty comprehension
    # payload reporting `scoped: true, company_id: 999` instead of an error.
    # Validate here, once, rather than in each of the eleven call sites.
    raw_company_id = payload.get("company_id")
    requested_explicitly = raw_company_id not in (None, "") and raw_company_id is not False
    requested_company_id = optional_int(raw_company_id)
    if requested_explicitly and (requested_company_id is None or requested_company_id <= 0):
        return {
            "domain_clause": None,
            "error": json_error(
                "invalid_company_id",
                f"company_id must be a positive integer, got {raw_company_id!r}.",
                400,
            ),
            "report": {
                "scoped": False,
                "company_id": None,
                "requested_company_id": raw_company_id,
                "reason": "invalid company_id requested",
            },
        }

    if requested_company_id and model_exists("res.company"):
        if not request.env["res.company"].sudo().browse(requested_company_id).exists():
            return {
                "domain_clause": None,
                "error": json_error(
                    "unknown_company",
                    f"No res.company record with id {requested_company_id} exists.",
                    404,
                ),
                "report": {
                    "scoped": False,
                    "company_id": None,
                    "requested_company_id": requested_company_id,
                    "reason": "unknown company_id requested",
                },
            }

    company_id = requested_company_id
    if not company_id and model_exists("res.company"):
        company_id = request.env.company.id

    if not company_id:
        return {
            "domain_clause": None,
            "error": None,
            "report": {
                "scoped": False,
                "company_id": None,
                "reason": "no active company available",
            },
        }

    if (
        _caller_allowed is not None
        and _caller_allowed != "*"
        and company_id not in _caller_allowed
    ):
        return {
            "domain_clause": None,
            "error": json_error(
                "company_not_allowed",
                f"This API key's company allowlist does not permit company_id {company_id}.",
                403,
            ),
            "report": {
                "scoped": False,
                "company_id": None,
                "requested_company_id": requested_company_id,
                "reason": "company_id denied by company allowlist",
            },
        }

    # Mirror Odoo's own multi-company record rule convention: company_id=False
    # means the record is shared across every company, not "belongs to no
    # company". A naive [("company_id", "=", company_id)] filter would wrongly
    # exclude those shared records (verified against this seeded DB: res.partner
    # dropped from 4 to 1 without the "|" clause below).
    return {
        "domain_clause": ["|", ("company_id", "=", False), ("company_id", "=", company_id)],
        "error": None,
        "report": {
            "scoped": True,
            "company_id": company_id,
            "requested": requested_company_id is not None,
        },
    }


def apply_create_company_default(model, values):
    """Default `company_id` on create to the caller's active company when the
    model is company-scoped and the caller did not specify one.

    AH-0153: write-path counterpart to `resolve_company_scope` (read-path).
    Without this, `create`/`execute_plan` writes land on
    `request.env.company` implicitly via ORM defaults, which is correct for
    the caller's own company but silently wrong once a request is issued
    on behalf of, or inspecting, a different company. Making the default
    explicit here keeps the response honest about which company a record
    was created in.

    AH-0159: unlike `resolve_company_scope`, this takes no top-level
    `company_id` override. That is intentional, not an oversight flagged by
    AH-0158 as still open — a caller that wants to create in a specific
    company already has the correct lever: set `values["company_id"]`
    directly (see `test_does_not_override_explicit_company_id`), the same
    way any other Odoo field is targeted on create. A second, parallel
    `payload["company_id"]` override here would just be a second way to say
    the same thing, with the confusing failure mode of two disagreeing
    company hints in one request.
    """
    if "company_id" in model._fields and not values.get("company_id") and model_exists("res.company"):
        active_company_id = request.env.company.id
        if active_company_id:
            values = dict(values)
            values.setdefault("company_id", active_company_id)
    return values


def foreign_company_records(model, records):
    """Return the subset of `records` that belong to a company other than
    the caller's active company. Records with `company_id=False` are shared
    across companies (mirrors the `resolve_company_scope` convention) and are
    never considered foreign.

    AH-0159: this always checks against `request.env.company.id`, never a
    request-supplied `company_id`, unlike the read-side `resolve_company_scope`.
    That asymmetry is intentional: on reads, `company_id` narrows which
    company's data to *summarize* — a low-risk convenience. On writes, the
    guard this function backs (`/write`, `/call`, `execute_plan`) is an
    authorization boundary that stops a caller from touching another
    company's records by accident. Accepting a JSON `company_id` here would
    let any caller relabel "my company" per-request and write across
    companies with no additional review — the existing `all_companies=true`
    escape hatch already covers the legitimate cross-company case, and it is
    an explicit, auditable, all-or-nothing opt-in rather than a silent
    per-request identity swap.
    """
    if "company_id" not in model._fields or not model_exists("res.company"):
        return model.browse()
    active_company_id = request.env.company.id
    if not active_company_id:
        return model.browse()
    return records.filtered(lambda record: record.company_id and record.company_id.id != active_company_id)


def company_currency_name():
    if not model_exists("res.company"):
        return None
    company = request.env.company.sudo()
    return company.currency_id.name if company.currency_id else None


def cockpit_model_unavailable(model_name):
    return {
        "available": False,
        "model": model_name,
        "summary": "Model is not installed in this Odoo database.",
    }


def cockpit_model(model_name):
    if not model_exists(model_name):
        return None
    return request.env[model_name].sudo().with_context(agentic_headless=True)


def cockpit_fields(model):
    return set(model._fields)


def cockpit_domain(model, clauses, company_domain_clause=None):
    fields = cockpit_fields(model)
    domain = [clause for clause in clauses if not clause or clause[0] in fields]
    if company_domain_clause and "company_id" in fields:
        domain = list(company_domain_clause) + domain
    return domain


def cockpit_company_scoped(model, company_domain_clause):
    return bool(company_domain_clause) and "company_id" in cockpit_fields(model)


def cockpit_search_read(model, domain, fields, limit, order=None):
    available = [field for field in fields if field in model._fields]
    if "display_name" not in available:
        available.append("display_name")
    order = cockpit_order(model, order)
    return model.search_read(
        domain=domain,
        fields=available,
        limit=limit,
        order=order,
    )


def cockpit_order(model, order):
    if order:
        first = str(order).split(",", 1)[0].strip().split(" ", 1)[0]
        if first in model._fields:
            return order
    return default_order(model)


def cockpit_sum(model, domain, field_name, limit=500):
    if field_name not in model._fields:
        return None
    rows = model.search_read(domain=domain, fields=[field_name], limit=limit)
    return sum(float(row.get(field_name) or 0) for row in rows)


def cockpit_count(model, domain):
    return model.search_count(domain)


def cockpit_revenue(limit, currency, company_domain_clause=None):
    model = cockpit_model("sale.order")
    if model is None:
        return cockpit_model_unavailable("sale.order")

    confirmed_domain = cockpit_domain(model, [("state", "in", ["sale", "done"])], company_domain_clause)
    quotation_domain = cockpit_domain(model, [("state", "in", ["draft", "sent"])], company_domain_clause)
    fields = ["name", "partner_id", "state", "amount_total", "date_order", "invoice_status"]
    return {
        "available": True,
        "model": "sale.order",
        "currency": currency,
        "company_scoped": cockpit_company_scoped(model, company_domain_clause),
        "confirmed_total": cockpit_sum(model, confirmed_domain, "amount_total"),
        "confirmed_count": cockpit_count(model, confirmed_domain),
        "quotation_total": cockpit_sum(model, quotation_domain, "amount_total"),
        "quotation_count": cockpit_count(model, quotation_domain),
        "top_confirmed_orders": cockpit_search_read(model, confirmed_domain, fields, limit, order="amount_total desc"),
    }


def cockpit_pipeline(limit, currency, company_domain_clause=None):
    model = cockpit_model("crm.lead")
    if model is None:
        return cockpit_model_unavailable("crm.lead")

    domain = cockpit_domain(model, [("active", "=", True)], company_domain_clause)
    rows = cockpit_search_read(
        model,
        domain,
        ["name", "partner_id", "stage_id", "expected_revenue", "probability", "priority", "date_deadline"],
        limit,
        order="expected_revenue desc",
    )
    total = sum(float(row.get("expected_revenue") or 0) for row in rows)
    weighted = sum(
        float(row.get("expected_revenue") or 0) * float(row.get("probability") or 0) / 100
        for row in rows
    )
    return {
        "available": True,
        "model": "crm.lead",
        "currency": currency,
        "company_scoped": cockpit_company_scoped(model, company_domain_clause),
        "open_count": cockpit_count(model, domain),
        "sample_total_expected_revenue": total,
        "sample_weighted_expected_revenue": weighted,
        "top_opportunities": rows,
        "note": "Pipeline totals are based on the returned sample limit until a read_group aggregation is added.",
    }


def cockpit_cash(limit, currency, company_domain_clause=None):
    model = cockpit_model("account.move")
    if model is None:
        return cockpit_model_unavailable("account.move")

    receivable_domain = cockpit_domain(
        model,
        [
            ("move_type", "=", "out_invoice"),
            ("state", "=", "posted"),
            ("payment_state", "in", ["not_paid", "partial"]),
        ],
        company_domain_clause,
    )
    payable_domain = cockpit_domain(
        model,
        [
            ("move_type", "=", "in_invoice"),
            ("state", "=", "posted"),
            ("payment_state", "in", ["not_paid", "partial"]),
        ],
        company_domain_clause,
    )
    amount_field = "amount_residual" if "amount_residual" in model._fields else "amount_total"
    fields = ["name", "partner_id", "move_type", "state", "payment_state", amount_field, "invoice_date_due"]
    return {
        "available": True,
        "model": "account.move",
        "currency": currency,
        "company_scoped": cockpit_company_scoped(model, company_domain_clause),
        "open_receivables_total": cockpit_sum(model, receivable_domain, amount_field),
        "open_receivables_count": cockpit_count(model, receivable_domain),
        "open_payables_total": cockpit_sum(model, payable_domain, amount_field),
        "open_payables_count": cockpit_count(model, payable_domain),
        "largest_open_receivables": cockpit_search_read(model, receivable_domain, fields, limit, order=f"{amount_field} desc"),
        "largest_open_payables": cockpit_search_read(model, payable_domain, fields, limit, order=f"{amount_field} desc"),
    }


def cockpit_inventory_risk(limit, company_domain_clause=None):
    model = cockpit_model("stock.quant")
    if model is None:
        return cockpit_model_unavailable("stock.quant")

    negative_domain = cockpit_domain(model, [("quantity", "<", 0)], company_domain_clause)
    reserved_domain = cockpit_domain(model, [("reserved_quantity", ">", 0)], company_domain_clause)
    fields = ["product_id", "location_id", "quantity", "reserved_quantity", "available_quantity"]
    return {
        "available": True,
        "model": "stock.quant",
        "company_scoped": cockpit_company_scoped(model, company_domain_clause),
        "negative_stock_count": cockpit_count(model, negative_domain),
        "reserved_stock_count": cockpit_count(model, reserved_domain),
        "negative_stock": cockpit_search_read(model, negative_domain, fields, limit, order="quantity asc"),
        "reserved_stock": cockpit_search_read(model, reserved_domain, fields, limit, order="reserved_quantity desc"),
    }


def cockpit_delivery_risk(limit, company_domain_clause=None):
    model = cockpit_model("stock.picking")
    if model is None:
        return cockpit_model_unavailable("stock.picking")

    now = odoo_fields.Datetime.now()
    domain = cockpit_domain(
        model,
        [
            ("state", "not in", ["done", "cancel"]),
            ("scheduled_date", "<", now),
            ("picking_type_code", "=", "outgoing"),
        ],
        company_domain_clause,
    )
    fields = ["name", "partner_id", "state", "scheduled_date", "picking_type_id", "origin"]
    return {
        "available": True,
        "model": "stock.picking",
        "company_scoped": cockpit_company_scoped(model, company_domain_clause),
        "overdue_outgoing_count": cockpit_count(model, domain),
        "overdue_outgoing": cockpit_search_read(model, domain, fields, limit, order="scheduled_date asc"),
    }


def cockpit_approvals(limit):
    model = cockpit_model("agentic.approval.request")
    if model is None:
        return cockpit_model_unavailable("agentic.approval.request")

    pending_domain = [("status", "=", "pending")]
    high_domain = [("status", "=", "pending"), ("risk", "=", "high")]
    fields = ["approval_reference", "status", "risk", "goal", "requested_by", "create_date"]
    return {
        "available": True,
        "model": "agentic.approval.request",
        "pending_count": cockpit_count(model, pending_domain),
        "pending_high_risk_count": cockpit_count(model, high_domain),
        "pending": cockpit_search_read(model, pending_domain, fields, limit, order="create_date desc"),
    }


def business_cockpit_insights(cockpit):
    insights = []
    revenue = cockpit.get("revenue") or {}
    pipeline = cockpit.get("pipeline") or {}
    cash = cockpit.get("cash") or {}
    inventory = cockpit.get("inventory_risk") or {}
    delivery = cockpit.get("delivery_risk") or {}
    approvals = cockpit.get("approvals") or {}

    if revenue.get("available") and not revenue.get("confirmed_count"):
        insights.append({
            "level": "commercial",
            "title": "No confirmed revenue found",
            "detail": "The cockpit sees quotations or CRM context, but no confirmed sale orders yet.",
        })
    if pipeline.get("available") and pipeline.get("open_count"):
        insights.append({
            "level": "pipeline",
            "title": "Open opportunities are ready for agent review",
            "detail": f"{pipeline.get('open_count')} CRM opportunities can be prioritized by expected and weighted revenue.",
        })
    if cash.get("available") and (cash.get("open_receivables_count") or cash.get("open_payables_count")):
        insights.append({
            "level": "cash",
            "title": "Cash exposure is visible",
            "detail": f"Open receivables: {cash.get('open_receivables_count')}; open payables: {cash.get('open_payables_count')}.",
        })
    if inventory.get("available") and inventory.get("negative_stock_count"):
        insights.append({
            "level": "inventory",
            "title": "Negative stock needs operational review",
            "detail": f"{inventory.get('negative_stock_count')} stock quants are below zero.",
        })
    if delivery.get("available") and delivery.get("overdue_outgoing_count"):
        insights.append({
            "level": "delivery",
            "title": "Overdue outgoing deliveries detected",
            "detail": f"{delivery.get('overdue_outgoing_count')} outgoing pickings are scheduled in the past and not done.",
        })
    if approvals.get("available") and approvals.get("pending_count"):
        insights.append({
            "level": "approval",
            "title": "Agent actions are waiting for human review",
            "detail": f"{approvals.get('pending_count')} pending approval requests, {approvals.get('pending_high_risk_count')} high risk.",
        })
    if not insights:
        insights.append({
            "level": "ready",
            "title": "Executive cockpit is available",
            "detail": "No immediate revenue, cash, inventory, delivery, or approval risks were detected from the tracked models.",
        })
    return insights


def normalized_model_events(model_name, domain_name, requested_fields, since, limit, company_domain_clause=None):
    if not model_exists(model_name):
        return {
            "model": model_name,
            "domain": domain_name,
            "available": False,
            "count": 0,
            "events": [],
            "company_scoped": False,
        }

    model = request.env[model_name].sudo().with_context(agentic_headless=True)
    all_fields = model.fields_get(attributes=["type"])
    date_domain = recent_activity_domain(all_fields, since)
    if not date_domain:
        return {
            "model": model_name,
            "domain": domain_name,
            "available": True,
            "count": 0,
            "events": [],
            "company_scoped": False,
        }

    company_scoped = bool(company_domain_clause) and "company_id" in all_fields
    domain = (list(company_domain_clause) + date_domain) if company_scoped else date_domain

    fields = available_fields(model, requested_fields)
    if "display_name" not in fields:
        fields.append("display_name")
    rows = model.search_read(
        domain=domain,
        fields=fields,
        limit=limit,
        order=default_order(model),
    )
    return {
        "model": model_name,
        "domain": domain_name,
        "available": True,
        "count": len(rows),
        "events": [
            normalize_business_event(model_name, domain_name, row)
            for row in rows
        ],
        "company_scoped": company_scoped,
    }


def build_okf_bundle(sample_limit):
    generated_at = odoo_fields.Datetime.now().replace(microsecond=0).isoformat() + "Z"
    modules = installed_modules()
    surface = [model_snapshot(model, domain, fields, sample_limit) for model, domain, fields in ERP_MODEL_CATALOG]
    domains = [domain_capability(model, domain, fields) for model, domain, fields in ERP_MODEL_CATALOG]
    company = company_snapshot()
    files = [
        okf_file(
            "index.md",
            okf_root_index(generated_at, company, surface, ENTITY_SUMMARY_CONFIG),
        ),
        okf_file(
            "log.md",
            okf_log(generated_at),
        ),
        okf_file(
            "business/company.md",
            okf_concept(
                {
                    "type": "Odoo Company",
                    "title": company.get("name") if company else "Odoo Company",
                    "description": "Current company context exposed by the agentic Odoo layer.",
                    "tags": ["odoo", "company", "business-context"],
                    "timestamp": generated_at,
                },
                okf_company_body(company),
            ),
        ),
        okf_file(
            "business/capabilities.md",
            okf_concept(
                {
                    "type": "Agentic API Capability Map",
                    "title": "Agentic Headless Capabilities",
                    "description": "Installed modules, tracked domains, operations, and guardrails available to agents.",
                    "resource": "/agentic/v1/capabilities",
                    "tags": ["odoo", "agentic-api", "capabilities"],
                    "timestamp": generated_at,
                },
                okf_capabilities_body(modules, domains),
            ),
        ),
    ]

    reverse_aliases = {}
    for alias, model_name in ENTITY_SUMMARY_ALIASES.items():
        reverse_aliases.setdefault(model_name, []).append(alias)

    files.extend(okf_domain_file(item, generated_at) for item in surface)
    files.extend(okf_operation_file(operation, generated_at) for operation in ALLOWED_OPERATIONS)
    files.extend(
        okf_entity_file(model_name, config, reverse_aliases.get(model_name, []), generated_at)
        for model_name, config in ENTITY_SUMMARY_CONFIG.items()
    )
    return {
        "bundle_name": "odoo-agentic-headless",
        "generated_at": generated_at,
        "files": files,
    }


def okf_file(path, content):
    return {
        "path": path,
        "content_type": "text/markdown; charset=utf-8",
        "content": content,
    }


def okf_root_index(generated_at, company, surface, entity_config=None):
    company_name = company.get("name") if company else "Unknown company"
    available = [item for item in surface if item["available"]]
    entity_lines = []
    if entity_config:
        for model_name, cfg in entity_config.items():
            slug = model_name.replace(".", "_")
            entity_lines.append(
                f"* [{cfg['label']}](entities/{slug}.md) - `{model_name}`"
            )
    return "\n".join([
        "---",
        'okf_version: "0.1"',
        "---",
        "# Odoo Agentic Headless Knowledge Bundle",
        "",
        f"Generated at `{generated_at}` from the Odoo database for **{company_name}**.",
        "",
        "# Business",
        "",
        "* [Company](business/company.md) - Current Odoo company context.",
        "* [Capabilities](business/capabilities.md) - Agent-facing API operations, models, and guardrails.",
        "",
        "# Entities",
        "",
        *entity_lines,
        "",
        "# Domains",
        "",
        *[
            f"* [{item['domain']}](domains/{item['domain']}.md) - `{item['model']}` with {item.get('count', 0)} records."
            for item in available
        ],
        "",
        "# Operations",
        "",
        *[
            f"* [{operation['name']}](operations/{operation['name']}.md) - {operation['effect']}."
            for operation in ALLOWED_OPERATIONS
        ],
        "",
    ])


def okf_log(generated_at):
    day = generated_at.split("T")[0]
    return "\n".join([
        "# Bundle Update Log",
        "",
        f"## {day}",
        "",
        "* **Creation**: Generated OKF v0.1 bundle from `/agentic/v1/okf_bundle`.",
        "",
    ])


def okf_concept(frontmatter, body):
    return "\n".join([
        "---",
        *[yaml_line(key, value) for key, value in frontmatter.items() if value not in (None, "", [])],
        "---",
        "",
        body.strip(),
        "",
    ])


def yaml_line(key, value):
    if isinstance(value, list):
        rendered = ", ".join(yaml_scalar(item) for item in value)
        return f"{key}: [{rendered}]"
    return f"{key}: {yaml_scalar(value)}"


def yaml_scalar(value):
    return json.dumps(str(value))


def okf_company_body(company):
    if not company:
        return "# Summary\n\nNo active company context was available."
    return "\n".join([
        "# Summary",
        "",
        f"* Company ID: `{company.get('id')}`",
        f"* Name: {company.get('name')}",
        f"* Currency: {company.get('currency') or 'Unknown'}",
        f"* Country: {company.get('country') or 'Unknown'}",
        "",
        "# Related Concepts",
        "",
        "* [Capabilities](/business/capabilities.md)",
    ])


def okf_capabilities_body(modules, domains):
    available = [domain for domain in domains if domain["available"]]
    unavailable = [domain for domain in domains if not domain["available"]]
    return "\n".join([
        "# Installed Modules",
        "",
        f"{len(modules)} modules installed.",
        "",
        ", ".join(f"`{module}`" for module in modules[:120]) or "No installed modules detected.",
        "",
        "# Available Domains",
        "",
        *[
            f"* [{domain['domain']}](/domains/{domain['domain']}.md) - `{domain['model']}`"
            for domain in available
        ],
        "",
        "# Unavailable Tracked Domains",
        "",
        *[
            f"* `{domain['model']}` ({domain['domain']})"
            for domain in unavailable
        ],
        "",
        "# Guardrails",
        "",
        "* API calls require a bearer token via `AGENTIC_HEADLESS_API_KEY`.",
        "* Private model methods are blocked.",
        f"* Search/read limits are capped at `{MAX_LIMIT}` records.",
        "* Financial and workflow-changing operations should require explicit approval before execution.",
    ])


def okf_domain_file(item, generated_at):
    return okf_file(
        f"domains/{item['domain']}.md",
        okf_concept(
            {
                "type": "Odoo Model Domain",
                "title": item["domain"],
                "description": f"Odoo model `{item['model']}` exposed as the {item['domain']} business domain.",
                "resource": f"odoo://model/{item['model']}",
                "tags": ["odoo", "erp-domain", item["domain"]],
                "timestamp": generated_at,
            },
            okf_domain_body(item),
        ),
    )


def okf_domain_body(item):
    lines = [
        "# Summary",
        "",
        f"* Model: `{item['model']}`",
        f"* Available: `{str(item['available']).lower()}`",
        f"* Record count: `{item.get('count', 0)}`",
        "",
    ]
    if item.get("fields"):
        lines.extend([
            "# Schema",
            "",
            "| Field |",
            "|-------|",
            *[f"| `{field}` |" for field in item["fields"]],
            "",
        ])
    if item.get("sample"):
        lines.extend([
            "# Examples",
            "",
            "```json",
            json.dumps(item["sample"], indent=2, default=str),
            "```",
            "",
        ])
    lines.extend([
        "# Related Concepts",
        "",
        "* [Capabilities](/business/capabilities.md)",
    ])
    return "\n".join(lines)


def okf_operation_file(operation, generated_at):
    return okf_file(
        f"operations/{operation['name']}.md",
        okf_concept(
            {
                "type": "Agentic API Endpoint",
                "title": operation["name"],
                "description": operation["effect"],
                "resource": operation["endpoint"],
                "tags": ["odoo", "agentic-api", operation["risk"]],
                "timestamp": generated_at,
            },
            okf_operation_body(operation),
        ),
    )


def okf_operation_body(operation):
    lines = [
        "# Summary",
        "",
        f"* Endpoint: `{operation['endpoint']}`",
        f"* Method: `{operation['method']}`",
        f"* Risk: `{operation['risk']}`",
        f"* Effect: `{operation['effect']}`",
        f"* Executes changes: `{str(operation.get('executes', operation['risk'] != 'low')).lower()}`",
    ]
    if "requires_approval" in operation:
        lines.append(f"* Requires approval: `{str(operation['requires_approval']).lower()}`")
    lines.extend([
        "",
        "# Related Concepts",
        "",
        "* [Capabilities](/business/capabilities.md)",
    ])
    return "\n".join(lines)


def _erp_domain_slug_for_model(model_name):
    for catalog_model, domain_slug, _fields in ERP_MODEL_CATALOG:
        if catalog_model == model_name:
            return domain_slug
    return None


def okf_entity_file(model_name, config, aliases, generated_at):
    slug = model_name.replace(".", "_")
    label = config.get("label", model_name)
    return okf_file(
        f"entities/{slug}.md",
        okf_concept(
            {
                "type": "Odoo Entity",
                "title": label,
                "description": f"Entity inspection schema for Odoo model `{model_name}`. Use with /agentic/v1/entity_summary and /agentic/v1/entity_timeline.",
                "resource": f"odoo://entity/{model_name}",
                "tags": ["odoo", "entity", model_name],
                "timestamp": generated_at,
            },
            okf_entity_body(model_name, config, aliases),
        ),
    )


def okf_entity_body(model_name, config, aliases):
    label = config.get("label", model_name)
    key_fields = config.get("key_fields", [])
    relations = config.get("relations", [])
    action_hints = config.get("action_hints", [])
    domain_slug = _erp_domain_slug_for_model(model_name)

    lines = [
        "# Summary",
        "",
        f"* Model: `{model_name}`",
        f"* Label: {label}",
    ]
    if aliases:
        lines.append(f"* Aliases: {', '.join(f'`{a}`' for a in sorted(aliases))}")
    lines.extend([
        "",
        "# Key Fields",
        "",
        "| Field |",
        "|-------|",
        *[f"| `{field}` |" for field in key_fields],
        "",
    ])
    if relations:
        lines.extend([
            "# Relations",
            "",
            *[
                f"* `{r['model']}` — {r['label']} (via `{r['field']}`)"
                for r in relations
            ],
            "",
        ])
    if action_hints:
        lines.extend([
            "# Agent Action Hints",
            "",
            *[f"* {hint}" for hint in action_hints],
            "",
        ])
    lines.extend([
        "# Inspection Endpoints",
        "",
        "* `POST /agentic/v1/entity_summary` — current state snapshot for a single record.",
        "* `POST /agentic/v1/entity_timeline` — ordered write history for a record from the audit log.",
        "* `POST /agentic/v1/nl_search` — find records of this type using natural language.",
        "",
        "# Related Concepts",
        "",
        "* [Capabilities](/business/capabilities.md)",
    ])
    if domain_slug:
        lines.append(f"* [{domain_slug}](/domains/{domain_slug}.md)")
    return "\n".join(lines)


def recent_activity_domain(all_fields, since):
    since_value = odoo_fields.Datetime.to_string(since)
    has_create = "create_date" in all_fields
    has_write = "write_date" in all_fields
    if has_create and has_write:
        return ["|", ("create_date", ">=", since_value), ("write_date", ">=", since_value)]
    if has_write:
        return [("write_date", ">=", since_value)]
    if has_create:
        return [("create_date", ">=", since_value)]
    return []


def normalize_business_event(model_name, domain_name, row):
    create_date = row.get("create_date")
    write_date = row.get("write_date")
    occurred_at = write_date or create_date
    event_type = "created"
    actor = row.get("create_uid")
    if write_date and write_date != create_date:
        event_type = "updated"
        actor = row.get("write_uid") or actor

    return {
        "id": f"{model_name}:{row.get('id')}:{event_type}:{occurred_at}",
        "domain": domain_name,
        "model": model_name,
        "record_id": row.get("id"),
        "record_name": row.get("display_name") or row.get("name"),
        "event_type": event_type,
        "occurred_at": occurred_at,
        "actor": relational_value(actor),
        "summary": business_event_summary(domain_name, row, event_type),
        "signals": business_event_signals(row),
    }


def business_event_summary(domain_name, row, event_type):
    name = row.get("display_name") or row.get("name") or f"record {row.get('id')}"
    state = plain_relational_value(row.get("state") or row.get("stage_id"))
    amount = row.get("amount_total") or row.get("expected_revenue")
    pieces = [f"{domain_name} {event_type}: {name}"]
    if state:
        pieces.append(f"state/stage={state}")
    if amount:
        pieces.append(f"amount={amount}")
    return "; ".join(pieces)


def business_event_signals(row):
    keys = [
        "partner_id",
        "state",
        "stage_id",
        "amount_total",
        "expected_revenue",
        "probability",
        "move_type",
        "scheduled_date",
        "date_order",
        "project_id",
        "user_id",
        "user_ids",
    ]
    return {
        key: jsonable(row.get(key))
        for key in keys
        if key in row and row.get(key) not in (None, False, [], "")
    }


def relational_value(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return {
            "id": value[0],
            "name": value[1],
        }
    return value


def plain_relational_value(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return value[1]
    return value


def business_event_insights(events, model_results):
    available = [result for result in model_results if result["available"]]
    inactive = [result["domain"] for result in available if not result["count"]]
    if not events:
        return [{
            "level": "quiet",
            "title": "No recent operational events",
            "detail": "No tracked CRM, Sales, Inventory, Accounting, or Project records changed in the selected window.",
        }]

    domains = {}
    for event in events:
        domains[event["domain"]] = domains.get(event["domain"], 0) + 1

    insights = [{
        "level": "activity",
        "title": "Recent business activity is available for agent review",
        "detail": ", ".join(f"{domain}: {count}" for domain, count in sorted(domains.items())),
    }]
    if inactive:
        insights.append({
            "level": "coverage",
            "title": "Some installed operational domains are quiet",
            "detail": f"No recent tracked changes for: {', '.join(sorted(set(inactive)))}.",
        })
    return insights


_ENDPOINT_KEYWORDS = {
    "snapshot": "/agentic/v1/business_snapshot",
    "business_snapshot": "/agentic/v1/business_snapshot",
    "events": "/agentic/v1/business_events",
    "business_events": "/agentic/v1/business_events",
    "cockpit": "/agentic/v1/business_cockpit",
    "business_cockpit": "/agentic/v1/business_cockpit",
    "execute": "/agentic/v1/execute_plan",
    "execute_plan": "/agentic/v1/execute_plan",
    "action_plan": "/agentic/v1/action_plan",
    "approval": "/agentic/v1/approval_requests",
    "approvals": "/agentic/v1/approval_requests",
    "audit": "/agentic/v1/audit_logs",
    "audit_logs": "/agentic/v1/audit_logs",
    "risk": "/agentic/v1/risk_classification",
    "risk_classification": "/agentic/v1/risk_classification",
    "capabilities": "/agentic/v1/capabilities",
    "okf": "/agentic/v1/okf_bundle",
    "schema": "/agentic/v1/schema",
    "search": "/agentic/v1/search_read",
    "create": "/agentic/v1/create",
    "write": "/agentic/v1/write",
    "permission": "/agentic/v1/permission_profiles",
    "profiles": "/agentic/v1/permission_profiles",
}


def _audit_query_extract_ids(payload_data, response_data):
    """Best-effort extraction of every record id referenced by a request log's
    payload/response JSON. Generalizes the single-id membership checks used by
    entity_timeline (_entity_timeline_id_in_payload/_entity_timeline_id_in_response)
    into a set-collection pass, since audit_query has no single target id to check
    against — it needs to know *every* id a given log entry might touch."""
    ids = set()

    def _collect(value):
        if isinstance(value, int) and not isinstance(value, bool):
            ids.add(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, int) and not isinstance(item, bool):
                    ids.add(item)

    if isinstance(payload_data, dict):
        _collect(payload_data.get("id"))
        _collect(payload_data.get("ids"))
        for op in payload_data.get("operations") or []:
            if isinstance(op, dict):
                _collect(op.get("id"))
                _collect(op.get("ids"))
        domain = payload_data.get("domain")
        if isinstance(domain, list):
            for clause in domain:
                if isinstance(clause, (list, tuple)) and len(clause) == 3 and clause[0] == "id":
                    _collect(clause[2])

    if isinstance(response_data, dict):
        for hint in response_data.get("rollback_hints") or []:
            if isinstance(hint, dict):
                _collect(hint.get("created_id"))
                _collect(hint.get("updated_ids"))
        _collect(response_data.get("id"))
        for rec in response_data.get("records") or []:
            if isinstance(rec, dict):
                _collect(rec.get("id"))
        for res in response_data.get("results") or []:
            if isinstance(res, dict):
                _collect(res.get("id"))
                _collect(res.get("ids"))

    return ids


def _audit_query_log_in_company_scope(log, company_domain_clause, company_field_cache):
    """True if this request log entry should be visible under company_domain_clause.

    Fail-open by design: a log entry is excluded only when it references at least
    one record id, that record's model carries company_id, and every referenced id
    that still exists resolves outside the scoped company. Anything undeterminable
    (no model_name, model without company_id, no extractable ids, or ids that no
    longer exist) is treated as in-scope so audit visibility of the caller's own
    action history is never silently dropped by a best-effort heuristic.
    """
    model_name = log.model_name
    if not model_name:
        return True

    if model_name not in company_field_cache:
        has_company_field = False
        if model_exists(model_name):
            try:
                has_company_field = "company_id" in request.env[model_name].sudo().fields_get(attributes=["type"])
            except Exception:
                has_company_field = False
        company_field_cache[model_name] = has_company_field
    if not company_field_cache[model_name]:
        return True

    try:
        payload_data = json.loads(log.payload_json or "{}")
    except (ValueError, TypeError):
        payload_data = {}
    try:
        response_data = json.loads(log.response_json or "{}")
    except (ValueError, TypeError):
        response_data = {}

    ids = _audit_query_extract_ids(payload_data, response_data)
    if not ids:
        return True

    try:
        in_scope_count = request.env[model_name].sudo().search_count(
            list(company_domain_clause) + [("id", "in", list(ids))]
        )
    except Exception:
        return True

    return in_scope_count > 0


def _approval_request_in_company_scope(record, company_domain_clause, company_field_cache):
    """True if this approval request should be visible under company_domain_clause.

    Fast path (added alongside the stored `company_id` field): when the record's own
    `company_id` was successfully resolved at creation time, just check it against
    `company_domain_clause` directly, same as any other company-scoped model -- no JSON
    parsing or extra queries needed.

    Fail-open fallback, mirroring `_audit_query_log_in_company_scope`: older records (or
    ones where creation-time inference was ambiguous/unresolvable) carry no `company_id`
    of their own, so scoping is inferred from the record ids their
    `normalized_operations_json` actually references. Only `write` operations touch an
    existing record (`create` makes a new one; `search_read` carries a domain, not a
    specific id) so those are the only operations checked. A request is excluded only
    when at least one write operation targets a company_id-carrying model and none of
    its ids resolve inside the scoped company; a plan with no checkable write operation
    always passes through.
    """
    if record.company_id:
        return bool(
            request.env["agentic.approval.request"].sudo().search_count(
                [("id", "=", record.id)] + list(company_domain_clause)
            )
        )

    try:
        operations = json.loads(record.normalized_operations_json or "[]")
    except (ValueError, TypeError):
        operations = []
    if not isinstance(operations, list):
        return True

    checkable = False
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("operation") != "write":
            continue
        model_name = operation.get("model")
        payload = operation.get("payload")
        if not model_name or not isinstance(payload, dict):
            continue
        ids = payload.get("ids")
        if not isinstance(ids, list):
            continue
        ids = [item for item in ids if isinstance(item, int) and not isinstance(item, bool)]
        if not ids:
            continue

        if model_name not in company_field_cache:
            has_company_field = False
            if model_exists(model_name):
                try:
                    has_company_field = "company_id" in request.env[model_name].sudo().fields_get(attributes=["type"])
                except Exception:
                    has_company_field = False
            company_field_cache[model_name] = has_company_field
        if not company_field_cache[model_name]:
            continue

        checkable = True
        try:
            in_scope_count = request.env[model_name].sudo().search_count(
                list(company_domain_clause) + [("id", "in", ids)]
            )
        except Exception:
            return True
        if in_scope_count > 0:
            return True

    return not checkable


def parse_natural_language_query(text):
    """Parse a natural-language audit query into Odoo domain + human interpretation."""
    import re

    q = text.lower()
    domain = []
    notes = []

    # Time extraction
    since_days = None
    m = re.search(r"last\s+(\d+)\s+day", q)
    if m:
        since_days = int(m.group(1))
        notes.append(f"time: last {since_days} day(s)")
    elif re.search(r"\blast\s+(\d+)\s+hour", q):
        mh = re.search(r"\blast\s+(\d+)\s+hour", q)
        since_days = max(int(mh.group(1)) / 24.0, 0.042)
        notes.append(f"time: last {mh.group(1)} hour(s)")
    elif re.search(r"\btoday\b|\bthis\s+hour\b", q):
        since_days = 1
        notes.append("time: today (last 24h)")
    elif re.search(r"\byesterday\b", q):
        since_days = 2
        notes.append("time: yesterday window (last 48h)")
    elif re.search(r"\bthis\s+week\b|\blast\s+week\b", q):
        since_days = 7
        notes.append("time: last 7 days")
    elif re.search(r"\bthis\s+month\b|\blast\s+month\b", q):
        since_days = 30
        notes.append("time: last 30 days")

    if since_days is not None:
        since = odoo_fields.Datetime.now() - timedelta(days=since_days)
        domain.append(("create_date", ">=", odoo_fields.Datetime.to_string(since)))

    # Success/failure status
    if re.search(r"\bfail(ed|ure|s)?\b|\berror(s)?\b|\bbroke(n)?\b|\bcrash(ed)?\b", q):
        domain.append(("ok", "=", False))
        notes.append("status: failed/errored calls only")
    elif re.search(r"\bsucc(ess|essful|eeded)?\b|\bworked\b|\bok\b|\bpassed\b", q):
        domain.append(("ok", "=", True))
        notes.append("status: successful calls only")

    # Authentication
    if re.search(r"\bunauth(enticated|orized)?\b|\bblocked\b|\baccess\s+denied\b|\brejected\b", q):
        domain.append(("authenticated", "=", False))
        notes.append("auth: unauthenticated/rejected calls only")
    elif re.search(r"\bauth(enticated)?\b", q) and not re.search(r"unauth", q):
        domain.append(("authenticated", "=", True))
        notes.append("auth: authenticated calls only")

    # Endpoint / operation detection — first keyword match wins
    matched_endpoint = None
    for kw, ep in sorted(_ENDPOINT_KEYWORDS.items(), key=lambda x: -len(x[0])):
        pattern = r"\b" + kw.replace("_", r"[\s_]?") + r"\b"
        if re.search(pattern, q):
            matched_endpoint = ep
            notes.append(f"endpoint: {ep}")
            break

    if matched_endpoint:
        domain.append(("endpoint", "=", matched_endpoint))

    if not notes:
        notes.append("no specific filters detected — returning all recent logs")

    return {
        "domain": domain,
        "interpretation": {
            "summary": "; ".join(notes),
            "filters_applied": notes,
            "since_days": since_days,
            "endpoint_filter": matched_endpoint,
        },
    }


# ── Natural-language record search (AH-0119) ──────────────────────────────────
# Entity catalog: each entry describes one ERP domain agents can query with
# plain English.  Status maps are evaluated at request time so date-sensitive
# statuses like "overdue" can use the current date safely.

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
    """Parse a free-text search query into entity + Odoo domain. No LLM required.

    Extracts: entity type, status, partner/name, time window, amount filter.
    Returns: {"entity": {...}, "domain": [...], "interpretation": {...}}.
    """
    import re

    q = normalize_text(text)
    domain = []
    filters = []

    # --- Entity resolution: longest matching keyword wins ---
    entity = None
    best_len = -1
    for ent in NL_SEARCH_ENTITIES:
        for kw in ent["keywords"]:
            kw_norm = " ".join(kw.lower().split())
            if re.search(r"\b" + re.escape(kw_norm) + r"\b", q) and len(kw_norm) > best_len:
                entity = dict(ent)
                entity = {k: list(v) if isinstance(v, list) else v for k, v in ent.items()}
                entity["matched_keyword"] = kw_norm
                best_len = len(kw_norm)
    if entity is None:
        # Fallback to customers
        entity = {k: list(v) if isinstance(v, list) else v for k, v in NL_SEARCH_ENTITIES[5].items()}
        entity["matched_keyword"] = None

    domain.extend(list(entity.get("base_domain") or []))

    # --- Status filter ---
    status_map = entity.get("status_map") or {}
    status_applied = False

    # Overdue: dynamic date at call time (cannot be precomputed)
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

    # --- Name / partner filter (uses original text for case-sensitive proper nouns) ---
    partner_field = entity.get("partner_field")
    name_match = None

    # Quoted string takes priority
    m_quoted = re.search(r'["\']([^"\']{2,})["\']', text)
    if m_quoted:
        name_match = m_quoted.group(1).strip()
    else:
        # Look for a proper-noun sequence after a preposition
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

    # --- Time window filter ---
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

    # --- Amount filter ---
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


ENTITY_SUMMARY_ALIASES = {
    "invoice": "account.move",
    "bill": "account.move",
    "sale_order": "sale.order",
    "purchase_order": "purchase.order",
    "opportunity": "crm.lead",
    "lead": "crm.lead",
    "delivery": "stock.picking",
    "shipment": "stock.picking",
    "picking": "stock.picking",
    "receipt": "stock.picking",
    "customer": "res.partner",
    "vendor": "res.partner",
    "partner": "res.partner",
    "product": "product.product",
    "employee": "hr.employee",
}

ENTITY_SUMMARY_CONFIG = {
    "account.move": {
        "label": "Invoice / Bill",
        "key_fields": [
            "name", "move_type", "state", "payment_state", "partner_id",
            "amount_total", "amount_residual", "currency_id",
            "invoice_date", "invoice_date_due", "ref", "journal_id", "user_id",
        ],
        "relations": [
            {
                "model": "account.move.line",
                "label": "invoice lines",
                "field": "move_id",
                "extra_domain": [("display_type", "=", "product")],
            },
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'sale orders for <partner>' to find the originating orders.",
            "Use /agentic/v1/approval_requests before any financial write on this invoice.",
            "Use /agentic/v1/action_plan with 'register payment for invoice <name>' to plan payment.",
        ],
    },
    "sale.order": {
        "label": "Sale Order",
        "key_fields": [
            "name", "state", "partner_id", "amount_total", "currency_id",
            "date_order", "commitment_date", "user_id", "team_id",
            "client_order_ref", "payment_term_id",
        ],
        "relations": [
            {"model": "sale.order.line", "label": "order lines", "field": "order_id"},
            {"model": "stock.picking", "label": "deliveries", "field": "sale_id"},
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'invoices for <partner>' to find related invoices.",
            "Use /agentic/v1/action_plan with 'confirm sale order <name>' to plan state transition.",
            "Use /agentic/v1/approval_requests before any write that changes the order state.",
        ],
    },
    "purchase.order": {
        "label": "Purchase Order",
        "key_fields": [
            "name", "state", "partner_id", "amount_total", "currency_id",
            "date_order", "date_approve", "date_planned", "user_id", "payment_term_id",
        ],
        "relations": [
            {"model": "purchase.order.line", "label": "order lines", "field": "order_id"},
            {"model": "stock.picking", "label": "receipts", "field": "purchase_id"},
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'bills for <vendor>' to find related vendor bills.",
            "Use /agentic/v1/action_plan with 'confirm purchase order <name>' to plan approval.",
        ],
    },
    "crm.lead": {
        "label": "CRM Opportunity",
        "key_fields": [
            "name", "stage_id", "partner_id", "expected_revenue", "probability",
            "date_deadline", "user_id", "team_id", "priority", "email_from", "phone",
        ],
        "relations": [],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'sale orders for <partner>' to find existing orders.",
            "Use /agentic/v1/action_plan with 'convert opportunity <name> to sale order' to plan conversion.",
        ],
    },
    "stock.picking": {
        "label": "Delivery / Receipt",
        "key_fields": [
            "name", "state", "partner_id", "picking_type_id", "origin",
            "scheduled_date", "date_done", "location_id", "location_dest_id",
        ],
        "relations": [
            {"model": "stock.move", "label": "move lines", "field": "picking_id"},
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'sale orders for <partner>' to find the originating order.",
            "Use /agentic/v1/action_plan with 'validate delivery <name>' to plan validation.",
            "Use /agentic/v1/approval_requests before any write on a confirmed delivery.",
        ],
    },
    "res.partner": {
        "label": "Customer / Vendor",
        "key_fields": [
            "name", "is_company", "customer_rank", "supplier_rank",
            "email", "phone", "street", "city", "country_id", "vat", "lang", "user_id",
        ],
        "relations": [
            {
                "model": "sale.order",
                "label": "sale orders",
                "field": "partner_id",
                "extra_domain": [("state", "not in", ["cancel"])],
            },
            {
                "model": "account.move",
                "label": "invoices",
                "field": "partner_id",
                "extra_domain": [("move_type", "in", ["out_invoice", "out_refund"])],
            },
            {
                "model": "purchase.order",
                "label": "purchase orders",
                "field": "partner_id",
                "extra_domain": [("state", "not in", ["cancel"])],
            },
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'overdue invoices for <name>' to surface payment risk.",
            "Use /agentic/v1/nl_search with 'confirmed sale orders for <name>' to review active business.",
        ],
    },
    "product.product": {
        "label": "Product",
        "key_fields": [
            "name", "type", "categ_id", "list_price", "standard_price",
            "uom_id", "active", "barcode", "default_code", "qty_available", "virtual_available",
        ],
        "relations": [
            {"model": "sale.order.line", "label": "sale order lines", "field": "product_id"},
            {"model": "purchase.order.line", "label": "purchase order lines", "field": "product_id"},
        ],
        "action_hints": [
            "Use /agentic/v1/nl_search with 'products below <qty>' to scan stock risk.",
            "Use /agentic/v1/action_plan with 'create purchase order for <product>' if stock is low.",
        ],
    },
    "product.template": {
        "label": "Product Template",
        "key_fields": [
            "name", "type", "categ_id", "list_price", "standard_price",
            "uom_id", "active", "barcode", "default_code", "qty_available", "virtual_available",
        ],
        "relations": [],
        "action_hints": [
            "Use /agentic/v1/nl_search to find sale or purchase orders referencing this product.",
        ],
    },
    "hr.employee": {
        "label": "Employee",
        "key_fields": [
            "name", "job_id", "department_id", "parent_id", "work_email",
            "mobile_phone", "company_id", "active", "job_title",
        ],
        "relations": [],
        "action_hints": [
            "Use /agentic/v1/schema to explore available HR models and their fields.",
        ],
    },
}


def audit_log_domain(payload):
    domain = []
    for field_name in ["endpoint", "operation", "model_name", "error_code"]:
        value = required_string(payload, field_name)
        if value:
            domain.append((field_name, "=", value))

    for field_name in ["ok", "authenticated"]:
        value = optional_bool(payload.get(field_name))
        if value is not None:
            domain.append((field_name, "=", value))

    try:
        status_min = int(payload.get("status_min")) if payload.get("status_min") is not None else None
    except (TypeError, ValueError):
        status_min = None
    try:
        status_max = int(payload.get("status_max")) if payload.get("status_max") is not None else None
    except (TypeError, ValueError):
        status_max = None
    if status_min is not None:
        domain.append(("status_code", ">=", status_min))
    if status_max is not None:
        domain.append(("status_code", "<=", status_max))

    since_days = payload.get("since_days")
    if since_days is not None:
        since = odoo_fields.Datetime.now() - timedelta(days=bounded_days(since_days))
        domain.append(("create_date", ">=", odoo_fields.Datetime.to_string(since)))

    return domain


def render_mobile_approvals(records, notice=None, error=None):
    cards = "\n".join(render_mobile_approval_card(record) for record in records)
    if not cards:
        cards = """
        <section class="empty">
            <h2>No approval requests yet</h2>
            <p>Create a demo request to show the full agentic ERP review flow.</p>
        </section>
        """

    notice_html = f'<div class="notice">{escape(notice)}</div>' if notice else ""
    error_html = f'<div class="error">{escape(error)}</div>' if error else ""
    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Agentic ERP Approvals</title>
    <style>
        :root {{
            color-scheme: light;
            --bg: #f7f8fb;
            --ink: #172033;
            --muted: #667085;
            --line: #d9dee8;
            --card: #ffffff;
            --accent: #155eef;
            --ok: #067647;
            --warn: #b54708;
            --bad: #b42318;
        }}
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            background: var(--bg);
            color: var(--ink);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            line-height: 1.35;
        }}
        header {{
            position: sticky;
            top: 0;
            z-index: 2;
            padding: 18px 16px 14px;
            background: rgba(247, 248, 251, .94);
            border-bottom: 1px solid var(--line);
            backdrop-filter: blur(12px);
        }}
        h1 {{ margin: 0; font-size: 24px; letter-spacing: 0; }}
        h2 {{ margin: 0 0 6px; font-size: 18px; }}
        .sub {{ margin-top: 5px; color: var(--muted); font-size: 14px; }}
        main {{ max-width: 760px; margin: 0 auto; padding: 16px; }}
        .actions {{
            display: grid;
            gap: 10px;
            margin: 0 0 14px;
        }}
        .card, .empty {{
            background: var(--card);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 14px;
            margin-bottom: 12px;
            box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
        }}
        .topline {{
            display: flex;
            align-items: flex-start;
            justify-content: space-between;
            gap: 12px;
            margin-bottom: 8px;
        }}
        .ref {{ font-size: 18px; font-weight: 700; }}
        .goal {{ font-size: 15px; margin: 4px 0 0; color: var(--muted); }}
        .chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0; }}
        .chip {{
            display: inline-flex;
            align-items: center;
            min-height: 26px;
            padding: 3px 8px;
            border-radius: 999px;
            border: 1px solid var(--line);
            font-size: 12px;
            color: var(--muted);
            background: #f9fafb;
        }}
        .chip.pending {{ color: var(--warn); background: #fffaeb; border-color: #fedf89; }}
        .chip.approved {{ color: var(--ok); background: #ecfdf3; border-color: #abefc6; }}
        .chip.rejected, .chip.cancelled {{ color: var(--bad); background: #fef3f2; border-color: #fecdca; }}
        .chip.consumed {{ color: #344054; background: #eef4ff; border-color: #c7d7fe; }}
        pre {{
            white-space: pre-wrap;
            overflow-wrap: anywhere;
            background: #101828;
            color: #f2f4f7;
            border-radius: 8px;
            padding: 12px;
            font-size: 12px;
            line-height: 1.4;
            max-height: 260px;
            overflow: auto;
        }}
        button {{
            width: 100%;
            min-height: 44px;
            border: 0;
            border-radius: 8px;
            padding: 10px 12px;
            font-size: 15px;
            font-weight: 700;
            background: var(--accent);
            color: white;
        }}
        .secondary {{ background: #344054; }}
        .danger {{ background: var(--bad); }}
        .ghost {{
            background: white;
            color: var(--ink);
            border: 1px solid var(--line);
        }}
        form {{ margin: 0; }}
        .buttonrow {{
            display: grid;
            grid-template-columns: 1fr;
            gap: 8px;
            margin-top: 10px;
        }}
        .notice, .error {{
            border-radius: 8px;
            padding: 10px 12px;
            margin-bottom: 12px;
            font-size: 14px;
            border: 1px solid;
        }}
        .notice {{ background: #ecfdf3; border-color: #abefc6; color: var(--ok); }}
        .error {{ background: #fef3f2; border-color: #fecdca; color: var(--bad); }}
        .meta {{ color: var(--muted); font-size: 12px; margin-top: 8px; }}
        @media (min-width: 620px) {{
            .actions {{ grid-template-columns: 1fr 1fr; }}
            .buttonrow {{ grid-template-columns: repeat(3, 1fr); }}
        }}
    </style>
</head>
<body>
    <header>
        <h1>Agentic ERP</h1>
        <div class="sub">Human approval queue for risky Odoo agent actions</div>
    </header>
    <main>
        {notice_html}
        {error_html}
        <section class="actions">
            <form method="post" action="/agentic/ui/approvals/demo">
                <button type="submit">Create demo approval</button>
            </form>
            <form method="get" action="/web">
                <button class="ghost" type="submit">Open Odoo backend</button>
            </form>
        </section>
        {cards}
    </main>
</body>
</html>"""


def render_mobile_approval_card(record):
    plan = escape(record.plan_json or "{}")
    status = escape(record.status or "")
    risk = escape(record.risk or "")
    ref = escape(record.approval_reference or "")
    goal = escape(record.goal or record.name or "")
    requested_by = escape(record.requested_by or "agent")
    created = escape(str(record.create_date or ""))
    approved_by = escape(record.approved_by_id.display_name if record.approved_by_id else "")
    buttons = render_mobile_approval_buttons(record)
    approved_by_html = f'<span class="chip">approved by {approved_by}</span>' if approved_by else ""
    return f"""
    <section class="card">
        <div class="topline">
            <div>
                <div class="ref">{ref}</div>
                <p class="goal">{goal}</p>
            </div>
            <span class="chip {status}">{status}</span>
        </div>
        <div class="chips">
            <span class="chip">risk: {risk}</span>
            <span class="chip">requested by {requested_by}</span>
            {approved_by_html}
        </div>
        <pre>{plan}</pre>
        {buttons}
        <div class="meta">Created {created}. Execution consumes the approval and records rollback hints in the audit trail.</div>
    </section>
    """


def render_mobile_approval_buttons(record):
    if record.status == "pending":
        return f"""
        <div class="buttonrow">
            <form method="post" action="/agentic/ui/approvals/{record.id}/approve">
                <button type="submit">Approve</button>
            </form>
            <form method="post" action="/agentic/ui/approvals/{record.id}/reject">
                <button class="danger" type="submit">Reject</button>
            </form>
            <form method="get" action="/web#id={record.id}&model=agentic.approval.request&view_type=form">
                <button class="ghost" type="submit">Backend</button>
            </form>
        </div>
        """
    if record.status == "approved":
        return f"""
        <div class="buttonrow">
            <form method="post" action="/agentic/ui/approvals/{record.id}/execute">
                <button class="secondary" type="submit">Execute approved plan</button>
            </form>
            <form method="get" action="/web#id={record.id}&model=agentic.approval.request&view_type=form">
                <button class="ghost" type="submit">Backend</button>
            </form>
        </div>
        """
    return f"""
    <div class="buttonrow">
        <form method="get" action="/web#id={record.id}&model=agentic.approval.request&view_type=form">
            <button class="ghost" type="submit">Backend</button>
        </form>
    </div>
    """


def html_response(html, status=200):
    return Response(html, status=status, content_type="text/html; charset=utf-8")


def redirect_mobile_approvals(approval_reference=None, notice=None, error=None):
    params = []
    if approval_reference:
        params.append(f"approval_reference={quote(str(approval_reference))}")
    if notice:
        params.append(f"notice={quote(str(notice))}")
    if error:
        params.append(f"error={quote(str(error))}")
    suffix = "?" + "&".join(params) if params else ""
    return request.redirect(f"/agentic/ui/approvals{suffix}")


def log_ui_execution(record, results):
    if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
        return
    operations = parse_logged_json(record.normalized_operations_json)
    request.env["agentic.request.log"].sudo().create({
        "name": f"UI execute {record.approval_reference}",
        "endpoint": "/agentic/ui/approvals/execute",
        "method": "POST",
        "operation": "execute_plan",
        "model_name": "agentic.approval.request",
        "status_code": 200,
        "ok": True,
        "authenticated": True,
        "remote_addr": request.httprequest.remote_addr,
        "user_agent": request.httprequest.user_agent.string,
        "payload_json": truncated_json({
            "approval_reference": record.approval_reference,
            "operations": operations,
        }),
        "response_json": truncated_json({
            "ok": True,
            "approval_reference": record.approval_reference,
            "executed_count": len(results),
            "results": results,
            "rollback_hints": rollback_hints(operations, results),
        }),
    })


def optional_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y"}:
            return True
        if normalized in {"0", "false", "no", "n"}:
            return False
    return None


def audit_log_filter_summary(payload, domain, limit, offset, include_payloads):
    return {
        "endpoint": required_string(payload, "endpoint") or None,
        "operation": required_string(payload, "operation") or None,
        "model_name": required_string(payload, "model_name") or None,
        "error_code": required_string(payload, "error_code") or None,
        "ok": optional_bool(payload.get("ok")),
        "authenticated": optional_bool(payload.get("authenticated")),
        "status_min": payload.get("status_min"),
        "status_max": payload.get("status_max"),
        "since_days": payload.get("since_days"),
        "limit": limit,
        "offset": offset,
        "include_payloads": include_payloads,
        "domain": domain,
    }


def audit_log_retention_policy(log_model):
    cutoff = odoo_fields.Datetime.now() - timedelta(days=AUDIT_LOG_RETENTION_DAYS)
    cutoff_string = odoo_fields.Datetime.to_string(cutoff)
    expired_count = log_model.search_count([("create_date", "<", cutoff_string)])
    return {
        "retention_days": AUDIT_LOG_RETENTION_DAYS,
        "cutoff": cutoff_string,
        "expired_count": expired_count,
        "control": "Review expired_count via prune_audit_logs (admin-only, approval-gated) to actually delete expired rows.",
    }


MIN_PRUNE_RETENTION_DAYS = 7
MAX_PRUNE_RETENTION_DAYS = 3650


def bounded_retention_days(value):
    parsed = optional_int(value)
    if parsed is None:
        parsed = AUDIT_LOG_RETENTION_DAYS
    return max(MIN_PRUNE_RETENTION_DAYS, min(parsed, MAX_PRUNE_RETENTION_DAYS))


def serialize_audit_log(log, include_payloads):
    item = {
        "id": log.id,
        "created_at": log.create_date,
        "endpoint": log.endpoint,
        "method": log.method,
        "operation": log.operation,
        "model": log.model_name,
        "status_code": log.status_code,
        "ok": log.ok,
        "error_code": log.error_code,
        "authenticated": log.authenticated,
        "remote_addr": log.remote_addr,
        "user_agent": log.user_agent,
    }
    if include_payloads:
        item.update({
            "payload": parse_logged_json(log.payload_json),
            "response": parse_logged_json(log.response_json),
        })
    return item


def parse_logged_json(value):
    try:
        return json.loads(value or "{}")
    except json.JSONDecodeError:
        return value


def approval_queue_available():
    return model_exists("agentic.approval.request") and table_exists("agentic_approval_request")


def approval_request_plan_and_ops(payload):
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    operations = plan.get("operations") if isinstance(plan, dict) else None
    if not operations:
        operations = payload.get("operations")
    if not isinstance(operations, list) or not operations:
        return None, None, json_error("invalid_approval_plan", "Expected a non-empty plan.operations or operations list.", 400)
    if len(operations) > 10:
        return None, None, json_error("too_many_operations", "Approval requests accept at most 10 operations.", 400)

    plan_all_companies = optional_bool(plan.get("all_companies")) or optional_bool(payload.get("all_companies"))
    normalized, validation_error = normalize_execution_operations(operations, plan_all_companies=plan_all_companies)
    if validation_error:
        return None, None, validation_error

    if not plan:
        plan = {
            "title": required_string(payload, "goal") or "Agentic action approval",
            "operations": operations,
        }
    return plan, normalized, None


APPROVAL_REQUEST_SORT_ORDERS = {
    "newest": "create_date desc, id desc",
    "oldest": "create_date asc, id asc",
    "risk": None,  # handled in Python — see approval_requests()
}

APPROVAL_RISK_RANK = {"high": 3, "medium": 2, "low": 1}


def approval_request_domain(payload):
    domain = []
    status = required_string(payload, "status")
    risk = required_string(payload, "risk")
    approval_reference = required_string(payload, "approval_reference")
    if status:
        domain.append(("status", "=", status))
    if risk:
        domain.append(("risk", "=", risk))
    if approval_reference:
        domain.append(("approval_reference", "=", approval_reference))
    since_days = payload.get("since_days")
    if since_days is not None:
        since = odoo_fields.Datetime.now() - timedelta(days=bounded_days(since_days))
        domain.append(("create_date", ">=", odoo_fields.Datetime.to_string(since)))
    goal_contains = required_string(payload, "goal_contains")
    if goal_contains:
        domain.append(("goal", "ilike", goal_contains))
    return domain


def serialize_approval_request(record, include_plan=False, include_execution_result=False):
    if not record:
        return None
    item = {
        "id": record.id,
        "approval_reference": record.approval_reference,
        "status": record.status,
        "risk": record.risk,
        "goal": record.goal,
        "requested_by": record.requested_by,
        "created_at": record.create_date,
        "company_id": record.company_id.id or None,
        "approved_by": record.approved_by_id.display_name if record.approved_by_id else None,
        "approved_at": record.approved_at,
        "consumed_at": record.consumed_at,
    }
    if include_plan:
        item.update({
            "plan": parse_logged_json(record.plan_json),
            "normalized_operations": parse_logged_json(record.normalized_operations_json),
            "approval_note": record.approval_note,
            "rejection_reason": record.rejection_reason,
        })
    if include_execution_result or record.execution_result_json:
        item["execution_result"] = parse_logged_json(record.execution_result_json)
    return item


def module_install_status_summary(record, cron_payload):
    """Combine an approval request's status with its scheduled ir.cron (if any).

    Returns ``(status_summary, narrative)``. Exists so module_install_status can
    tell a caller whether an async module install (scheduled via ir.cron) actually
    ran, is still retrying, or failed — ir.cron does not surface exceptions to the
    HTTP caller by itself, only via its own ``failure_count``/``first_failure_date``
    bookkeeping, which a plain re-read of the approval request would miss.
    """
    if record.status == "consumed":
        return "consumed", (
            f"Approval {record.approval_reference} is consumed — the module install completed. "
            "See execution_result for the before/after module states."
        )
    if record.status == "rejected":
        return "rejected", f"Approval {record.approval_reference} was rejected; the install did not run."
    if record.status == "cancelled":
        return "cancelled", f"Approval {record.approval_reference} was cancelled; the install did not run."
    if record.status == "pending":
        return "pending_approval", (
            f"Approval {record.approval_reference} is still pending; an Odoo operator must approve it "
            "before the install can run."
        )

    # status == "approved"
    if not cron_payload:
        return "approved_not_scheduled", (
            f"Approval {record.approval_reference} is approved but no async install has been scheduled yet "
            "(or module_install was never called again with async=true)."
        )
    if cron_payload["failure_count"]:
        if cron_payload["active"]:
            return "scheduled_failed_retrying", (
                f"Scheduled install job {cron_payload['cron_id']} has failed "
                f"{cron_payload['failure_count']} time(s), first at {cron_payload['first_failure_date']}, "
                "and is still active — Odoo's scheduler will retry it. Check server logs around that "
                "timestamp for the underlying exception."
            )
        return "scheduled_failed_deactivated", (
            f"Scheduled install job {cron_payload['cron_id']} failed repeatedly (first at "
            f"{cron_payload['first_failure_date']}) and Odoo deactivated it after too many retries. "
            "The module install did not complete; a human must investigate the server logs and either "
            "reactivate the cron or install manually via the Odoo Apps menu."
        )
    if cron_payload["active"]:
        return "scheduled_pending", (
            f"Scheduled install job {cron_payload['cron_id']} has not run yet (or is running now); "
            "poll again shortly."
        )
    return "scheduled_completed_unconfirmed", (
        f"Scheduled install job {cron_payload['cron_id']} finished and deactivated itself with no recorded "
        "failure, but the approval request is still 'approved' rather than 'consumed'. This is unexpected — "
        "check server logs for the job around its last nextcall."
    )


def infer_operations_risk(operations):
    return classify_operations_risk(operations)["risk"]


def classify_operations_risk(operations):
    """Classify a list of proposed operations for destructive/financial risk.

    Works on both normalized execute operations and raw action-plan operation
    templates. Does not execute anything; it only scores intent so callers can
    require approval, block, or surface the risk to a human or agent.
    """
    factors = [classify_one_operation(operation, index) for index, operation in enumerate(operations or [])]
    overall = "low"
    for factor in factors:
        overall = higher_risk(overall, factor["risk"])
    financial = any(factor["financial"] for factor in factors)
    destructive = any(factor["destructive"] for factor in factors)
    requires_approval = overall in {"medium", "high"}
    return {
        "risk": overall,
        "financial": financial,
        "destructive": destructive,
        "requires_approval": requires_approval,
        "requires_durable_approval_reference": requires_approval,
        "operation_count": len(factors),
        "factors": factors,
        "summary": risk_classification_summary(overall, financial, destructive, len(factors)),
    }


def classify_one_operation(operation, index):
    if not isinstance(operation, dict):
        return {
            "index": index,
            "operation": None,
            "model": None,
            "risk": "high",
            "financial": False,
            "destructive": False,
            "reasons": ["Operation is not a structured object and cannot be safely classified."],
        }

    name = (required_string(operation, "operation") or "").lower()
    payload = operation_payload(operation) or {}
    model = (required_string(operation, "model") or required_string(payload, "model") or "").strip()
    values = operation_values(operation, payload)
    financial = bool(model) and model in FINANCIAL_MODELS
    destructive = name in DESTRUCTIVE_OPERATIONS
    reasons = []
    risk = "low"

    if destructive:
        risk = "high"
        reasons.append(f"Destructive '{name}' permanently removes records.")
    elif name in ARBITRARY_OPERATIONS:
        risk = "high"
        reasons.append("Arbitrary model method call can trigger workflows outside typed guardrails.")
    elif name in WRITE_OPERATIONS:
        risk = "medium"
        reasons.append(f"'{name}' changes persisted business records.")
        if financial:
            risk = "high"
            reasons.append(f"Targets financial model '{model}' affecting accounting state.")
        sensitive = sorted(STATE_SENSITIVE_FIELDS & set(values.keys()))
        if sensitive:
            risk = "high"
            reasons.append(f"Modifies state-sensitive field(s): {', '.join(sensitive)}.")
    elif name in READ_ONLY_OPERATIONS or not name:
        reasons.append("Read-only or metadata operation with no state change.")
    else:
        risk = "medium"
        reasons.append(f"Unrecognized operation '{name}' treated as medium risk by default.")

    if financial and risk != "high":
        reasons.append(f"Operates on financial model '{model}'.")

    return {
        "index": operation.get("index", index),
        "operation": name or None,
        "model": model or None,
        "risk": risk,
        "financial": financial,
        "destructive": destructive,
        "reasons": reasons,
    }


def operation_values(operation, payload):
    for source in (payload, operation):
        if not isinstance(source, dict):
            continue
        for key in ("values", "vals", "data"):
            candidate = source.get(key)
            if isinstance(candidate, dict):
                return candidate
    return {}


def higher_risk(current, candidate):
    if RISK_LEVEL_ORDER.get(candidate, 0) > RISK_LEVEL_ORDER.get(current, 0):
        return candidate
    return current


def risk_classification_summary(overall, financial, destructive, count):
    if count == 0:
        return "No operations supplied; nothing to classify."
    tags = []
    if destructive:
        tags.append("destructive")
    if financial:
        tags.append("financial")
    detail = f" ({', '.join(tags)})" if tags else ""
    plural = "operation" if count == 1 else "operations"
    return f"{count} {plural} classified as {overall} risk{detail}."


def requires_durable_approval_reference(operations):
    return infer_operations_risk(operations) in {"medium", "high"}


def is_durable_approval_reference(value):
    return bool(value and isinstance(value, str) and value.startswith("AHR-"))


def validate_approval_reference(approval_reference, normalized_operations):
    if not approval_queue_available():
        return json_error("approval_queue_unavailable", "The approval queue is not installed; use an external approval reference.", 503)

    record = request.env["agentic.approval.request"].sudo().search(
        [("approval_reference", "=", approval_reference)],
        limit=1,
    )
    if not record:
        return json_error("approval_reference_unknown", f"Unknown approval reference: {approval_reference}", 404)
    if record.status != "approved":
        return json_error(
            "approval_reference_not_approved",
            f"Approval reference {approval_reference} is {record.status}, not approved.",
            403,
        )

    approved_operations = parse_logged_json(record.normalized_operations_json)
    if comparable_operations(approved_operations) != comparable_operations(normalized_operations):
        return json_error(
            "approval_reference_plan_mismatch",
            "The approved operations do not match the execute_plan operations.",
            403,
        )
    return record


def comparable_operations(operations):
    return json.dumps(operations, default=str, sort_keys=True)


def demo_write_operation():
    if model_exists("crm.lead"):
        lead = demo_crm_lead()
        values = {}
        if "probability" in lead._fields:
            values["probability"] = 88
        if "priority" in lead._fields:
            values["priority"] = "3"
        if not values and "description" in lead._fields:
            values["description"] = "Agentic ERP demo: escalated from mobile approval UI."
        if values:
            return {
                "operation": "write",
                "purpose": "Escalate a strategic CRM opportunity after agent review.",
                "payload": {
                    "model": "crm.lead",
                    "ids": [lead.id],
                    "values": values,
                },
            }

    partner = demo_partner()
    field_name = demo_partner_write_field()
    return {
        "operation": "write",
        "purpose": "Mark a strategic customer for proactive executive follow-up.",
        "payload": {
            "model": "res.partner",
            "ids": [partner.id],
            "values": {
                field_name: demo_partner_field_value(field_name),
            },
        },
    }


def demo_crm_lead():
    partner = demo_partner()
    lead_model = request.env["crm.lead"].sudo()
    lead = lead_model.search([("name", "=", "Glob.ai Renewal - South Region")], limit=1)
    if lead:
        return lead
    values = {
        "name": "Glob.ai Renewal - South Region",
        "partner_id": partner.id,
        "expected_revenue": 185000,
        "probability": 62,
    }
    if "type" in lead_model._fields:
        values["type"] = "opportunity"
    if "priority" in lead_model._fields:
        values["priority"] = "2"
    return lead_model.create(values)


def demo_partner():
    partner_model = request.env["res.partner"].sudo()
    partner = partner_model.search([("name", "=", "Glob.ai Demo Customer")], limit=1)
    if partner:
        return partner
    return partner_model.create({
        "name": "Glob.ai Demo Customer",
        "email": "buyer@globai-demo.example",
        "phone": "+598 2900 0000",
        "website": "https://glob.ai",
    })


def demo_partner_write_field():
    fields = request.env["res.partner"]._fields
    for field_name in ["comment", "website", "phone", "email"]:
        if field_name in fields:
            return field_name
    return "name"


def demo_partner_field_value(field_name):
    if field_name == "comment":
        return "Agentic ERP demo: executive follow-up approved from mobile review UI."
    if field_name == "website":
        return "https://glob.ai/demo-approved"
    if field_name == "phone":
        return "+598 2900 0001"
    if field_name == "email":
        return "approved-buyer@globai-demo.example"
    return "Glob.ai Demo Customer - Approved"


def domain_capability(model_name, domain_name, requested_fields):
    if not model_exists(model_name):
        return {
            "domain": domain_name,
            "model": model_name,
            "available": False,
            "readable": False,
            "writable": False,
            "fields": [],
        }

    model = request.env[model_name].sudo().with_context(agentic_headless=True)
    fields = model.fields_get(attributes=["type", "readonly", "required", "relation"])
    field_names = available_fields(model, requested_fields)
    return {
        "domain": domain_name,
        "model": model_name,
        "available": True,
        "readable": True,
        "writable": has_writable_fields(fields),
        "fields": [
            {
                "name": field_name,
                "type": fields[field_name].get("type"),
                "relation": fields[field_name].get("relation"),
                "required": bool(fields[field_name].get("required")),
                "readonly": bool(fields[field_name].get("readonly")),
            }
            for field_name in field_names
        ],
    }


class ExecutionPlanError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def normalize_execution_operations(operations, plan_all_companies=False):
    normalized = []
    for index, operation in enumerate(operations):
        if not isinstance(operation, dict):
            return None, json_error("invalid_operation", f"Operation {index} must be an object.", 400)

        operation_name = required_string(operation, "operation")
        if operation_name not in {"search_read", "create", "write"}:
            return None, json_error(
                "unsupported_operation",
                f"Operation {index} uses unsupported operation '{operation_name}'. execute_plan currently supports search_read, create, and write.",
                400,
            )

        payload = operation_payload(operation)
        if not isinstance(payload, dict):
            return None, json_error("invalid_operation_payload", f"Operation {index} must include an object payload.", 400)
        if contains_placeholder(payload):
            return None, json_error(
                "unresolved_placeholder",
                f"Operation {index} still contains '<...>' placeholders. Replace templates with concrete values before execution.",
                400,
            )

        model_name = required_string(payload, "model") or required_string(operation, "model")
        if not model_name:
            return None, json_error("missing_model", f"Operation {index} is missing a model.", 400)
        if not model_exists(model_name):
            return None, json_error("unknown_model", f"Operation {index} references unknown model: {model_name}", 404)
        if operation_name in {"create", "write"} and model_name == "account.move":
            return None, json_error(
                "financial_write_blocked",
                "execute_plan blocks account.move writes until the approval queue and financial risk classifier exist.",
                403,
            )

        normalized.append({
            "index": index,
            "operation": operation_name,
            "model": model_name,
            "payload": payload,
            "purpose": operation.get("purpose"),
            "all_companies": plan_all_companies or optional_bool(operation.get("all_companies")),
        })
    return normalized, None


def operation_payload(operation):
    payload = operation.get("payload")
    if isinstance(payload, dict):
        return payload
    payload_template = operation.get("payload_template")
    if isinstance(payload_template, dict):
        return payload_template
    return None


def contains_placeholder(value):
    if isinstance(value, str):
        return "<" in value and ">" in value
    if isinstance(value, list):
        return any(contains_placeholder(item) for item in value)
    if isinstance(value, tuple):
        return any(contains_placeholder(item) for item in value)
    if isinstance(value, dict):
        return any(contains_placeholder(item) for item in value.values())
    return False


def execute_operation(operation):
    model = request.env[operation["model"]].sudo().with_context(agentic_headless=True)
    payload = operation["payload"]
    operation_name = operation["operation"]

    if operation_name == "search_read":
        rows = model.search_read(
            domain=payload.get("domain") or [],
            fields=payload.get("fields"),
            offset=bounded_offset(payload.get("offset")),
            limit=bounded_limit(payload.get("limit", 80)),
            order=payload.get("order"),
        )
        return {
            "index": operation["index"],
            "operation": operation_name,
            "model": operation["model"],
            "ok": True,
            "count": len(rows),
            "rows": rows,
        }

    if operation_name == "create":
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ExecutionPlanError("invalid_values", f"Operation {operation['index']} expected object field 'values'.")
        values = apply_create_company_default(model, values)
        record = model.create(values)
        return {
            "index": operation["index"],
            "operation": operation_name,
            "model": operation["model"],
            "ok": True,
            "id": record.id,
            "display_name": record.display_name,
        }

    if operation_name == "write":
        ids = payload.get("ids")
        values = payload.get("values")
        if not isinstance(ids, list) or not all(isinstance(item, int) for item in ids):
            raise ExecutionPlanError("invalid_ids", f"Operation {operation['index']} expected integer list field 'ids'.")
        if not isinstance(values, dict):
            raise ExecutionPlanError("invalid_values", f"Operation {operation['index']} expected object field 'values'.")
        records = model.browse(ids).exists()
        if not operation.get("all_companies"):
            blocked = foreign_company_records(model, records)
            if blocked:
                raise ExecutionPlanError(
                    "cross_company_write_blocked",
                    f"Operation {operation['index']} refuses to write {len(blocked)} record(s) belonging to a "
                    "different company than the caller's active company. Pass all_companies=true (per-operation "
                    "or plan-level) to override.",
                    403,
                )
        previous_values = previous_field_values(records, values)
        records.write(values)
        return {
            "index": operation["index"],
            "operation": operation_name,
            "model": operation["model"],
            "ok": True,
            "updated": len(records),
            "ids": records.ids,
            "previous_values": previous_values,
            "rollback_plan": rollback_plan_for_previous_values(operation["model"], previous_values),
        }

    raise ExecutionPlanError("unsupported_operation", f"Unsupported operation: {operation_name}")


def rollback_hints(operations, results):
    hints = []
    for operation, result in zip(operations, results):
        if operation["operation"] == "create":
            hints.append({
                "operation_index": operation["index"],
                "created_model": operation["model"],
                "created_id": result.get("id"),
                "hint": "Review and archive/delete the created record if the approved action was wrong.",
            })
        elif operation["operation"] == "write":
            hints.append({
                "operation_index": operation["index"],
                "updated_model": operation["model"],
                "updated_ids": result.get("ids", []),
                "previous_values": result.get("previous_values", []),
                "rollback_plan": result.get("rollback_plan"),
                "hint": "Review the captured previous values, then execute the rollback plan only after a fresh approval.",
            })
    if not hints:
        hints.append({
            "operation_index": None,
            "hint": "Read-only operations do not require rollback.",
        })
    return hints


def previous_field_values(records, values):
    if not records or not isinstance(values, dict):
        return []

    field_names = [field for field in values if field in records._fields]
    if not field_names:
        return []

    return [
        {
            "id": item["id"],
            "values": {
                field: jsonable(item.get(field))
                for field in field_names
            },
        }
        for item in records.read(field_names)
    ]


def rollback_plan_for_previous_values(model_name, previous_values):
    return {
        "operations": [
            {
                "operation": "write",
                "model": model_name,
                "payload": {
                    "model": model_name,
                    "ids": [item["id"]],
                    "values": item["values"],
                },
            }
            for item in previous_values
        ],
    }


def select_action_plan_template(goal):
    normalized_goal = normalize_text(goal)
    scored = [
        (keyword_score(normalized_goal, template.get("keywords") or []), template)
        for template in ACTION_PLAN_TEMPLATES
    ]
    score, template = max(scored, key=lambda item: item[0])
    if score:
        return template
    return {
        "intent": "generic_review_then_plan",
        "title": "Inspect ERP context before proposing execution",
        "keywords": [],
        "required_models": [],
        "required_inputs": ["specific target record or business object", "desired outcome"],
        "optional_inputs": ["domain", "date range", "constraints"],
        "operations": [
            {
                "operation": "capabilities",
                "endpoint": "/agentic/v1/capabilities",
                "model": None,
                "purpose": "Discover installed domains, writable models, allowed operations, and safety gaps.",
                "payload_template": {},
            },
            {
                "operation": "business_snapshot",
                "endpoint": "/agentic/v1/business_snapshot",
                "model": None,
                "purpose": "Understand the business surface before choosing model-specific operations.",
                "payload_template": {
                    "sample_limit": 3,
                },
            },
        ],
    }


def normalize_text(value):
    return " ".join(str(value or "").lower().split())


def keyword_score(normalized_goal, keywords):
    return sum(1 for keyword in keywords if keyword in normalized_goal)


def unavailable_required_models(template):
    return [
        model_name
        for model_name in template.get("required_models") or []
        if not model_exists(model_name)
    ]


def resolve_operation_placeholders(operations, candidate_values):
    candidate_values = candidate_values if isinstance(candidate_values, dict) else {}
    resolved = copy.deepcopy(operations or [])
    for operation in resolved:
        payload_template = operation.get("payload_template")
        if isinstance(payload_template, dict):
            operation["payload_template"] = _resolve_placeholder_value(payload_template, candidate_values)
    unresolved = sorted({
        placeholder
        for operation in resolved
        for placeholder in _collect_placeholders(operation.get("payload_template"))
    })
    return resolved, unresolved


def _resolve_placeholder_value(value, candidate_values):
    if isinstance(value, str):
        if value in candidate_values:
            return candidate_values[value]
        if "<" in value and ">" in value:
            resolved_value = value
            for key, replacement in candidate_values.items():
                if isinstance(key, str) and key in resolved_value:
                    resolved_value = resolved_value.replace(key, str(replacement))
            return resolved_value
        return value
    if isinstance(value, list):
        return [_resolve_placeholder_value(item, candidate_values) for item in value]
    if isinstance(value, dict):
        return {key: _resolve_placeholder_value(item, candidate_values) for key, item in value.items()}
    return value


def _collect_placeholders(value):
    if isinstance(value, str):
        return [value] if "<" in value and ">" in value else []
    if isinstance(value, list):
        return [item for element in value for item in _collect_placeholders(element)]
    if isinstance(value, dict):
        return [item for element in value.values() for item in _collect_placeholders(element)]
    return []


def inferred_plan_risk(template):
    operation_names = {operation["operation"] for operation in template.get("operations") or []}
    models = {operation.get("model") for operation in template.get("operations") or []}
    if "call" in operation_names or "account.move" in models:
        return "high"
    if {"create", "write"} & operation_names or "stock.picking" in models:
        return "medium"
    return "low"


def action_plan_confidence(goal, template):
    if template["intent"] == "generic_review_then_plan":
        return "low"
    score = keyword_score(normalize_text(goal), template.get("keywords") or [])
    if score >= 2:
        return "high"
    return "medium"


def available_fields(model, requested_fields):
    all_fields = model.fields_get(attributes=["string", "type"])
    return [field for field in requested_fields if field in all_fields]


def has_writable_fields(fields):
    return any(
        not field.get("readonly")
        for field in fields.values()
    )


def addon_version():
    if not model_exists("ir.module.module"):
        return None
    module = request.env["ir.module.module"].sudo().search(
        [("name", "=", "agentic_headless")],
        limit=1,
    )
    return module.installed_version if module else None


def default_order(model):
    fields = model.fields_get(attributes=["type"])
    if "write_date" in fields:
        return "write_date desc"
    if "create_date" in fields:
        return "create_date desc"
    return "id desc"


def business_insights(available, modules):
    by_model = {item["model"]: item for item in available}
    insights = []

    partner_count = by_model.get("res.partner", {}).get("count", 0)
    if partner_count <= 2:
        insights.append({
            "level": "setup",
            "title": "Business graph is still mostly empty",
            "detail": "Only demo/base contacts were found. Importing real customers, vendors and employees should be the first ingestion step.",
        })

    absent_domains = [
        domain for model, domain, _fields in ERP_MODEL_CATALOG
        if model not in by_model and domain not in {"contacts", "companies", "users"}
    ]
    if absent_domains:
        insights.append({
            "level": "coverage",
            "title": "ERP surface is not fully installed",
            "detail": f"Missing operational domains: {', '.join(absent_domains[:8])}. Install only the ones needed for the target vertical.",
        })

    if "sale" not in modules and "crm" not in modules:
        insights.append({
            "level": "opportunity",
            "title": "Sales understanding layer is the next obvious wedge",
            "detail": "CRM and Sales are not installed yet. A headless sales cockpit can become the first SAP-replacement demo story.",
        })

    if not insights:
        insights.append({
            "level": "ready",
            "title": "Core ERP surface is available",
            "detail": "The installed models expose enough structure for agentic workflows and executive snapshots.",
        })

    return insights


def business_snapshot_trend(surface):
    previous = previous_business_snapshot()
    if not previous:
        return {
            "available": False,
            "baseline": True,
            "summary": "No previous successful business snapshot was found. This response becomes the trend baseline.",
            "changes": [],
        }

    previous_surface = previous.get("payload", {}).get("erp_surface") or []
    previous_by_model = {
        item.get("model"): item
        for item in previous_surface
        if isinstance(item, dict) and item.get("model")
    }
    changes = []
    net_count_delta = 0

    for item in surface:
        prior = previous_by_model.get(item["model"], {})
        previous_count = int(prior.get("count") or 0)
        current_count = int(item.get("count") or 0)
        delta = current_count - previous_count
        net_count_delta += delta
        availability_changed = bool(prior.get("available")) != bool(item.get("available"))
        if delta or availability_changed:
            changes.append({
                "domain": item["domain"],
                "model": item["model"],
                "previous_count": previous_count,
                "current_count": current_count,
                "delta": delta,
                "availability_changed": availability_changed,
            })

    return {
        "available": True,
        "baseline": False,
        "compared_to": {
            "request_log_id": previous["id"],
            "captured_at": previous["create_date"],
        },
        "changed_domains": len(changes),
        "net_count_delta": net_count_delta,
        "changes": changes,
        "summary": trend_summary(changes, net_count_delta),
    }


def previous_business_snapshot():
    logs = list_successful_business_snapshot_logs(limit=20)
    return logs[0] if logs else None


def list_successful_business_snapshot_logs(limit=200):
    """Return successful business_snapshot audit logs, newest first, as
    [{"id", "create_date", "payload"}, ...]. Used both by the single-step
    trend_memory block inside business_snapshot and by diff_summary, which
    lets an agent compare any two historical snapshots."""
    if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
        return []

    logs = request.env["agentic.request.log"].sudo().search(
        [
            ("endpoint", "=", "/agentic/v1/business_snapshot"),
            ("ok", "=", True),
            ("status_code", ">=", 200),
            ("status_code", "<", 300),
        ],
        order="create_date desc, id desc",
        limit=limit,
    )
    result = []
    for log in logs:
        try:
            payload = json.loads(log.response_json or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("erp_surface"), list):
            result.append({
                "id": log.id,
                "create_date": log.create_date,
                "payload": payload,
            })
    return result


def diff_surfaces(from_surface, to_surface):
    """Generic erp_surface diff used by diff_summary. Distinct field names
    (from_count/to_count) from business_snapshot_trend's previous_count/
    current_count so the two endpoints' response shapes stay independent."""
    from_by_model = {
        item.get("model"): item
        for item in from_surface
        if isinstance(item, dict) and item.get("model")
    }
    changes = []
    net_delta = 0
    for item in to_surface:
        if not isinstance(item, dict) or not item.get("model"):
            continue
        prior = from_by_model.get(item["model"], {})
        from_count = int(prior.get("count") or 0)
        to_count = int(item.get("count") or 0)
        delta = to_count - from_count
        net_delta += delta
        availability_changed = bool(prior.get("available")) != bool(item.get("available"))
        if delta or availability_changed:
            changes.append({
                "domain": item.get("domain"),
                "model": item["model"],
                "from_count": from_count,
                "to_count": to_count,
                "delta": delta,
                "availability_changed": availability_changed,
            })
    return changes, net_delta


def diff_modules(from_modules, to_modules):
    from_set = set(from_modules or [])
    to_set = set(to_modules or [])
    return {
        "added": sorted(to_set - from_set),
        "removed": sorted(from_set - to_set),
    }


def diff_summary_narrative(changes, net_delta, module_diff, from_captured_at, to_captured_at):
    if not changes and not module_diff["added"] and not module_diff["removed"]:
        return (
            f"No tracked ERP domain counts or installed modules changed between "
            f"{from_captured_at} and {to_captured_at}."
        )

    parts = []
    if changes:
        direction = "increased" if net_delta > 0 else "decreased" if net_delta < 0 else "changed"
        top_changes = sorted(changes, key=lambda item: abs(item["delta"]), reverse=True)[:3]
        domains = ", ".join(f"{item['domain']} ({item['delta']:+d})" for item in top_changes)
        parts.append(
            f"Tracked ERP records {direction} by {net_delta:+d} overall between "
            f"{from_captured_at} and {to_captured_at}. Largest domain changes: {domains}."
        )
    if module_diff["added"]:
        parts.append(f"Modules newly seen installed: {', '.join(module_diff['added'][:5])}.")
    if module_diff["removed"]:
        parts.append(f"Modules no longer listed: {', '.join(module_diff['removed'][:5])}.")
    return " ".join(parts)


SAAS_ONBOARDING_CATALOG = [
    {
        "domain": "Sales",
        "module": "sale_management",
        "label": "Sales quotations and orders",
        "keywords": ["sell", "sells", "selling", "sales", "quotation", "quote", "sales order", "sell products", "sell services"],
    },
    {
        "domain": "Purchasing",
        "module": "purchase",
        "label": "Purchase orders and vendor management",
        "keywords": ["purchase", "buy", "buying", "vendor", "supplier", "procurement", "purchase order"],
    },
    {
        "domain": "Inventory",
        "module": "stock",
        "label": "Inventory and warehouse management",
        "keywords": ["inventory", "stock", "warehouse", "delivery", "shipping", "fulfillment", "fulfil", "logistics"],
    },
    {
        "domain": "Accounting",
        "module": "account",
        "label": "Invoicing and accounting",
        "keywords": ["invoice", "invoicing", "accounting", "bookkeeping", "payment", "receivable", "payable", "billing"],
    },
    {
        "domain": "CRM",
        "module": "crm",
        "label": "CRM pipeline and opportunities",
        "keywords": ["lead", "leads", "opportunity", "opportunities", "crm", "pipeline", "prospect", "prospecting"],
    },
    {
        "domain": "Projects",
        "module": "project",
        "label": "Project and task management",
        "keywords": ["project", "projects", "task", "tasks", "milestone", "timesheet", "billable hours"],
    },
    {
        "domain": "HR",
        "module": "hr",
        "label": "Employee and HR management",
        "keywords": ["employee", "employees", "hr", "human resources", "payroll", "staff", "headcount", "onboarding employee"],
    },
    {
        "domain": "Manufacturing",
        "module": "mrp",
        "label": "Manufacturing and production",
        "keywords": ["manufacture", "manufacturing", "bill of materials", "bom", "production", "assembly", "work order"],
    },
]


SAAS_ONBOARDING_DEPENDENCIES = {
    "sale_management": ["account"],
    "purchase": ["account"],
    "stock": [],
    "account": [],
    "crm": [],
    "project": [],
    "hr": [],
    "mrp": ["stock", "purchase"],
}


MODEL_TO_SAAS_MODULE = {
    "crm.lead": "crm",
    "sale.order": "sale_management",
    "account.move": "account",
    "stock.picking": "stock",
    "purchase.order": "purchase",
    "project.task": "project",
    "hr.employee": "hr",
    "mrp.production": "mrp",
}


def saas_onboarding_gap_for_unavailable_models(unavailable_models):
    """Map action_plan's unavailable_models onto the saas_onboarding module
    catalog so a blocked plan tells the agent which module(s) to install and
    in what order, instead of just naming the missing Odoo model.
    """
    required_modules = []
    for model_name in unavailable_models:
        module = MODEL_TO_SAAS_MODULE.get(model_name)
        if module and module not in required_modules:
            required_modules.append(module)

    if not required_modules:
        return None

    current_modules = set(installed_modules())
    gap_modules = [module for module in required_modules if module not in current_modules]
    install_order = compute_saas_onboarding_install_order(gap_modules)
    catalog_by_module = {entry["module"]: entry for entry in SAAS_ONBOARDING_CATALOG}

    gaps = []
    for module in install_order:
        entry = catalog_by_module.get(module, {})
        gaps.append({
            "module": module,
            "domain": entry.get("domain", module),
            "label": entry.get("label", module),
            "depends_on": [
                dep for dep in SAAS_ONBOARDING_DEPENDENCIES.get(module, []) if dep in gap_modules
            ],
        })

    narrative = (
        f"Install {' -> '.join(install_order)} via /agentic/v1/saas_onboarding to unblock this plan."
        if install_order
        else "Required modules are installed but the model is still unavailable; check the Odoo module state directly."
    )

    return {
        "unavailable_models": unavailable_models,
        "required_modules": required_modules,
        "gaps": gaps,
        "install_order": install_order,
        "narrative": narrative,
    }


def compute_saas_onboarding_install_order(gap_modules):
    """Topologically sort gap modules by SAAS_ONBOARDING_DEPENDENCIES, considering
    only prerequisite modules that are themselves gaps (already-installed modules
    do not need to be reordered). Falls back to catalog order on any cycle
    (shouldn't happen with the static dependency map above).
    """
    gap_set = set(gap_modules)
    remaining = list(gap_modules)
    ordered = []
    visited = set()

    def visit(module, stack):
        if module in visited or module not in gap_set:
            return
        if module in stack:
            # Cycle guard: skip re-entering, preserves original relative order.
            return
        stack.add(module)
        for dep in SAAS_ONBOARDING_DEPENDENCIES.get(module, []):
            visit(dep, stack)
        stack.discard(module)
        if module not in visited:
            visited.add(module)
            ordered.append(module)

    for module in remaining:
        visit(module, set())

    return ordered


def match_saas_onboarding_intent(text):
    lowered = text.lower()
    matches = []
    for entry in SAAS_ONBOARDING_CATALOG:
        matched_keywords = [kw for kw in entry["keywords"] if kw in lowered]
        if matched_keywords:
            matches.append({
                "entry": entry,
                "matched_keywords": matched_keywords,
                "score": len(matched_keywords),
            })
    matches.sort(key=lambda item: item["score"], reverse=True)
    return matches


def saas_onboarding_narrative(intent, recommended, already_installed, gaps, install_order=None):
    if not recommended:
        catalog_domains = ", ".join(entry["domain"] for entry in SAAS_ONBOARDING_CATALOG)
        return (
            f"No confident module matches for the given intent. Try mentioning concrete business "
            f"activities (e.g. 'sell products', 'track inventory', 'invoice customers'). "
            f"Recognized domains: {catalog_domains}."
        )

    parts = [f"Matched {len(recommended)} module domain(s) for the stated intent."]
    if gaps:
        gap_labels = ", ".join(item["label"] for item in gaps)
        parts.append(f"Not yet installed: {gap_labels}.")
        if install_order and len(install_order) > 1:
            parts.append(f"Recommended install order: {' -> '.join(install_order)}.")
    if already_installed:
        installed_labels = ", ".join(item["label"] for item in already_installed)
        parts.append(f"Already covered by installed modules: {installed_labels}.")
    return " ".join(parts)


def company_scope_check(model_name, domain_name):
    if not model_exists(model_name):
        return {"model": model_name, "domain": domain_name, "available": False, "has_company_id": None}
    model = request.env[model_name].sudo()
    all_fields = model.fields_get(attributes=["string", "type"])
    return {
        "model": model_name,
        "domain": domain_name,
        "available": True,
        "has_company_id": "company_id" in all_fields,
    }


def multi_company_readiness_narrative(
    companies, multi_company_active, company_scoped_models, gaps, allowlist_configured=False
):
    if not multi_company_active:
        return (
            f"Only {len(companies)} company record exists in this database, so cross-company data "
            "leakage is not currently possible; the gaps below still apply if a second company is "
            "created later."
        )
    scoped_domains = ", ".join(sorted({item["domain"] for item in company_scoped_models})) or "none"
    parts = [
        f"{len(companies)} companies exist in this database ({', '.join(c['name'] for c in companies)}).",
        f"{len(company_scoped_models)} tracked ERP model(s) are company-scoped in Odoo ({scoped_domains}). "
        f"{len(COMPANY_SCOPED_READ_ENDPOINTS)} comprehension endpoints already accept a company_id filter "
        "(or all_companies: true) via resolve_company_scope, and create/execute_plan honor an explicit "
        "values['company_id'] on write, so per-call company targeting is not the open gap it once was.",
    ]
    if allowlist_configured:
        parts.append(
            "AGENTIC_HEADLESS_COMPANY_ALLOWLIST is configured, so at least one API key is locked to a "
            "fixed set of company ids it may request via company_id/all_companies (see "
            "company_allowlist.caller_allowed_companies for the token on this request)."
        )
    # AH-0179: the "session-level switching" gap this used to name is closed —
    # /agentic/v1/switch_company mints a short-lived company_cursor a caller
    # can mint once and echo on every call instead of repeating company_id.
    parts.append(
        "A caller can mint a short-lived company_cursor via /agentic/v1/switch_company and echo it "
        "back as 'company_cursor' on any scoped call instead of repeating company_id."
    )
    return " ".join(parts)


def optional_int(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def trend_summary(changes, net_count_delta):
    if not changes:
        return "No tracked ERP domain counts changed since the previous successful business snapshot."

    direction = "increased" if net_count_delta > 0 else "decreased" if net_count_delta < 0 else "changed"
    top_changes = sorted(changes, key=lambda item: abs(item["delta"]), reverse=True)[:3]
    domains = ", ".join(
        f"{item['domain']} ({item['delta']:+d})"
        for item in top_changes
    )
    return f"Tracked ERP records {direction} by {net_count_delta:+d} overall. Largest domain changes: {domains}."


def bounded_limit(value):
    try:
        limit = int(value)
    except (TypeError, ValueError):
        limit = 80
    return max(1, min(limit, MAX_LIMIT))


def bounded_days(value):
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = 7
    return max(1, min(days, 90))


def bounded_offset(value):
    try:
        offset = int(value)
    except (TypeError, ValueError):
        offset = 0
    return max(0, offset)


def jsonable(value):
    if hasattr(value, "ids"):
        return value.ids
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}
    return str(value)


def json_response(payload, status=200):
    log_api_response(payload, status)
    return Response(
        json.dumps(payload, default=str),
        status=status,
        content_type="application/json",
    )


def json_error(code, message, status):
    return json_response({
        "ok": False,
        "error": {
            "code": code,
            "message": message,
        },
    }, status=status)


def log_api_response(payload, status):
    if not model_exists("agentic.request.log") or not table_exists("agentic_request_log"):
        return

    try:
        path = request.httprequest.path
        body = read_json()
        error = payload.get("error") if isinstance(payload, dict) else None
        operation = path.rsplit("/", 1)[-1] if path else None
        expected = os.getenv("AGENTIC_HEADLESS_API_KEY", "").strip()
        header = request.httprequest.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()

        with request.env.cr.savepoint():
            request.env["agentic.request.log"].sudo().create({
                "name": f"{request.httprequest.method} {path}",
                "endpoint": path,
                "method": request.httprequest.method,
                "operation": operation,
                "model_name": body.get("model") if isinstance(body, dict) else None,
                "status_code": status,
                "ok": bool(payload.get("ok")) if isinstance(payload, dict) else status < 400,
                "error_code": error.get("code") if isinstance(error, dict) else None,
                "authenticated": bool(expected and token == expected),
                "remote_addr": request.httprequest.remote_addr,
                "user_agent": request.httprequest.user_agent.string,
                "payload_json": truncated_json(body),
                "response_json": truncated_json(payload),
            })
    except Exception:
        # Audit logging must never break the operational API path.
        return


def table_exists(table_name):
    with request.env.cr.savepoint():
        request.env.cr.execute("SELECT to_regclass(%s)", [table_name])
        return bool(request.env.cr.fetchone()[0])


def truncated_json(value):
    rendered = json.dumps(value, default=str, sort_keys=True)
    if len(rendered) <= MAX_LOG_JSON_CHARS:
        return rendered
    return rendered[:MAX_LOG_JSON_CHARS] + "...[truncated]"
