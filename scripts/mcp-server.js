#!/usr/bin/env node
// MCP server that exposes the Odoo Agentic Headless API as tools for GEAI agents.
// Complies with AH-0103.
//
// Usage:
//   ODOO_BASE_URL=http://localhost:8069 ODOO_AGENTIC_API_KEY=your-key node scripts/mcp-server.js
//
// GEAI registers this via:
//   { "mcpServers": { "odoo": { "command": "node", "args": ["scripts/mcp-server.js"] } } }

import { createServer } from "node:http";
import { createInterface } from "node:readline";

const ODOO_BASE_URL = process.env.ODOO_BASE_URL || "http://localhost:8069";
const API_KEY = process.env.ODOO_AGENTIC_API_KEY || "";
const AGENTIC_PROFILE = process.env.AGENTIC_HEADLESS_PROFILE || "admin";

// ── Tool definitions ──────────────────────────────────────────────────────────

const TOOLS = [
  {
    name: "odoo_business_snapshot",
    description:
      "Get a real-time snapshot of the business: record counts across CRM, Sales, Inventory, Accounting, Projects, and HR. Includes trend memory comparing to the previous snapshot.",
    inputSchema: {
      type: "object",
      properties: {
        sample_limit: {
          type: "integer",
          description: "Max sample records per domain (default 5)",
          default: 5,
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and count records across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_business_events",
    description:
      "Get recent business events (creates and writes) across CRM, Sales, Inventory, Accounting, and Projects. Returns normalized event list with actor metadata and business signals.",
    inputSchema: {
      type: "object",
      properties: {
        limit: {
          type: "integer",
          description: "Max events per domain (default 10)",
          default: 10,
        },
        hours: {
          type: "integer",
          description: "Lookback window in hours (default 48)",
          default: 48,
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and count events across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_business_cockpit",
    description:
      "Get an executive business cockpit: revenue, CRM pipeline, cash exposure (receivables/payables), inventory risk, delivery risk, and pending approval requests.",
    inputSchema: {
      type: "object",
      properties: {
        limit: {
          type: "integer",
          description: "Max sample records per cockpit section (default 20, max 50)",
          default: 20,
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and aggregate cockpit metrics across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_action_plan",
    description:
      "Given a natural-language business goal, return a typed executable plan of Odoo operations WITHOUT executing them. Includes risk classification and approval requirements.",
    inputSchema: {
      type: "object",
      required: ["goal"],
      properties: {
        goal: {
          type: "string",
          description: "Business goal in natural language (e.g. 'Follow up on overdue invoices')",
        },
        candidate_values: {
          type: "object",
          description: "Optional pre-filled values for plan placeholders",
        },
      },
    },
  },
  {
    name: "odoo_plan_and_submit",
    description:
      "Chains action_plan -> saas_onboarding module gap check -> approval_requests into one call. Given a " +
      "natural-language goal (and optional candidate_values), builds a plan and, if it is fully resolved and " +
      "not blocked by missing modules, submits a durable AHR-... approval request in one step. Returns status " +
      "'blocked' (missing Odoo modules), 'needs_input' (call again with candidate_values for the listed " +
      "unresolved_placeholders), 'not_approval_eligible' (comprehension-only plan, nothing to submit), or " +
      "'submitted_for_approval' (approval_request created, ready for operator review).",
    inputSchema: {
      type: "object",
      required: ["goal"],
      properties: {
        goal: {
          type: "string",
          description: "Business goal in natural language (e.g. 'create a purchase order to buy from vendor Acme')",
        },
        candidate_values: {
          type: "object",
          description:
            "Map of exact placeholder strings from a prior action_plan/plan_and_submit response " +
            "(e.g. {\"<customer name>\": \"Acme Corp\", \"<quantity>\": 5}) to concrete values.",
        },
        requested_by: {
          type: "string",
          description: "Optional label identifying the requesting agent/user (default 'agentic-api').",
        },
        approval_note: {
          type: "string",
          description: "Optional note to attach to the created approval request.",
        },
      },
    },
  },
  {
    name: "odoo_execute_plan",
    description:
      "Execute a previously approved action plan. Requires approved=true and a durable approval_reference (AHR-...) for medium/high risk operations. Returns rollback hints.",
    inputSchema: {
      type: "object",
      required: ["plan", "approved"],
      properties: {
        plan: {
          type: "object",
          description: "The plan object returned by odoo_action_plan",
        },
        approved: {
          type: "boolean",
          description: "Must be true — confirms the plan has been reviewed by a human",
        },
        approval_reference: {
          type: "string",
          description: "Durable approval reference (AHR-...) required for medium/high risk plans",
        },
      },
    },
  },
  {
    name: "odoo_approval_requests",
    description:
      "Create or list durable approval requests for risky agent actions. Use this to queue operations for human review before executing.",
    inputSchema: {
      type: "object",
      properties: {
        action: {
          type: "string",
          enum: ["list", "create"],
          description: "List pending approvals or create a new request",
          default: "list",
        },
        goal: {
          type: "string",
          description: "Business goal (required for action=create)",
        },
        plan: {
          type: "object",
          description: "Plan to approve (required for action=create)",
        },
        risk: {
          type: "string",
          enum: ["low", "medium", "high"],
          description: "Risk level of the plan",
        },
        requested_by: {
          type: "string",
          description: "Agent or user requesting the approval",
        },
        status_filter: {
          type: "string",
          enum: ["pending", "approved", "rejected", "consumed", "all"],
          description: "Filter for list action",
          default: "pending",
        },
        goal_contains: {
          type: "string",
          description:
            "For action=list: case-insensitive substring match against the approval's goal text, " +
            "for finding approvals by what they are trying to do (e.g. 'manufacture' or 'vendor X').",
        },
        sort: {
          type: "string",
          enum: ["newest", "oldest", "risk"],
          description:
            "List ordering: newest (default), oldest (oldest-pending-first, for an operator queue), " +
            "or risk (highest-risk first, ties broken oldest-first)",
          default: "newest",
        },
        company_id: {
          type: "integer",
          description:
            "For action=list: exclude requests whose write operations target a different company's records than this one. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "For action=list: set true to disable company scoping and list approvals across every company (default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_audit_logs",
    description:
      "Query the agentic audit log for API call history. Filter by endpoint, operation, model, status, or time window.",
    inputSchema: {
      type: "object",
      properties: {
        endpoint: { type: "string", description: "Filter by endpoint path" },
        operation: { type: "string", description: "Filter by operation name" },
        status: { type: "string", enum: ["ok", "error", "unauthorized"] },
        recent_hours: {
          type: "integer",
          description: "Lookback window in hours (default 24)",
          default: 24,
        },
        limit: { type: "integer", default: 20 },
        include_payloads: {
          type: "boolean",
          description: "Include request/response payloads",
          default: false,
        },
        company_id: {
          type: "integer",
          description:
            "Best-effort company scope: hide log entries whose payload/response references a record id that resolves to a different company (defaults to caller's active company)",
        },
        all_companies: {
          type: "boolean",
          description: "Disable company scoping and return matching logs across every company",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_risk_classification",
    description:
      "Classify the risk level of a set of planned Odoo operations before executing them. Returns risk level, financial/destructive flags, and per-operation risk factors.",
    inputSchema: {
      type: "object",
      required: ["operations"],
      properties: {
        operations: {
          type: "array",
          description: "Array of planned operations to classify",
          items: {
            type: "object",
            properties: {
              operation: { type: "string" },
              model: { type: "string" },
              fields: { type: "object" },
            },
          },
        },
      },
    },
  },
  {
    name: "odoo_permission_profiles",
    description:
      "List available permission profiles (executive, ops, finance, admin) and the currently active profile for this session.",
    inputSchema: {
      type: "object",
      properties: {},
    },
  },
  {
    name: "odoo_capabilities",
    description:
      "Discover Odoo capabilities: installed modules, tracked ERP models, allowed/risky operations, and current safety guardrails.",
    inputSchema: {
      type: "object",
      properties: {},
    },
  },
  {
    name: "odoo_okf_bundle",
    description:
      "Export Odoo business context as Open Knowledge Format (OKF) Markdown files. Returns a structured knowledge bundle about the company's ERP state.",
    inputSchema: {
      type: "object",
      properties: {},
    },
  },
  {
    name: "odoo_audit_query",
    description:
      "Search the agentic audit log using natural language. Understands time windows ('today', 'yesterday', 'last 7 days', 'this week'), status filters ('failed', 'unauthorized'), and endpoint/operation keywords. Returns a parsed_query interpretation block and matching log entries. Use this to ask retrospective questions about agent action history.",
    inputSchema: {
      type: "object",
      required: ["query"],
      properties: {
        query: {
          type: "string",
          description:
            "Natural language audit query (e.g. 'show me failed requests today', 'what did the agent write this week', 'unauthorized calls yesterday')",
        },
        limit: {
          type: "integer",
          description: "Max log entries to return (default 50, max 200)",
          default: 50,
        },
        include_payloads: {
          type: "boolean",
          description: "Include request/response payload JSON in results",
          default: false,
        },
        company_id: {
          type: "integer",
          description:
            "Best-effort company scope: hide log entries whose payload/response references a record id that resolves to a different company (defaults to caller's active company)",
        },
        all_companies: {
          type: "boolean",
          description: "Disable company scoping and return matching logs across every company",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_events_poll",
    description:
      "Poll for new Odoo business events since a specific ISO timestamp. Returns normalized activity from CRM, Sales, Inventory, Accounting, and Projects that occurred after the given cursor. Use the returned 'next_since' value as the cursor in the next call to receive only new events. Ideal for agent loops that need to track what changed between checks.",
    inputSchema: {
      type: "object",
      properties: {
        since: {
          type: "string",
          description:
            "ISO 8601 datetime cursor (e.g. '2026-07-09 08:00:00'). Only events after this timestamp are returned. Defaults to 60 seconds ago.",
        },
        domains: {
          type: "string",
          description:
            "Comma-separated domain filter: crm, sales, inventory, accounting, projects. Defaults to all domains.",
        },
        company_id: {
          type: "integer",
          description:
            "Scope events to this company id instead of the caller's active company. Mutually exclusive with all_companies.",
        },
        all_companies: {
          type: "boolean",
          description: "Return events across every company instead of scoping to one.",
        },
        company_cursor: {
          type: "string",
          description:
            "A cursor minted by odoo_switch_company; resolves to the company scope it was minted with, without repeating company_id. Mutually exclusive with company_id.",
        },
      },
    },
  },
  {
    name: "odoo_agent_context",
    description:
      "Session-priming bundle: capabilities summary, ERP domain record counts, pending agent approvals, and recent business events. " +
      "Call without 'since' at session start to get the last 3 days of events. " +
      "Pass 'since': <previous response's next_since> on subsequent calls to receive only new events since the last check — ideal for agent loops that refresh context periodically without re-fetching the full window.",
    inputSchema: {
      type: "object",
      properties: {
        since: {
          type: "string",
          description:
            "ISO-8601 timestamp cursor. When provided, only events after this timestamp are returned. Use the 'next_since' value from the previous response to chain incremental refreshes.",
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and count records/events across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
        company_cursor: {
          type: "string",
          description:
            "A cursor minted by odoo_switch_company; resolves to the company scope it was minted with, without repeating company_id. Mutually exclusive with company_id.",
        },
      },
    },
  },
  {
    name: "odoo_agent_digest",
    description:
      "Morning-briefing digest: ranked alerts (critical/warning/info), recommended next actions, and a narrative headline + briefing text ready to relay to a human executive. " +
      "Synthesises cockpit metrics, recent business events, and pending approvals in a single call. " +
      "Use 'period' to scope recent events: 'today' (default), 'week', or 'month'.",
    inputSchema: {
      type: "object",
      properties: {
        period: {
          type: "string",
          enum: ["today", "week", "month"],
          description:
            "Time window for recent business events. 'today' = last 24h, 'week' = last 7 days, 'month' = last 30 days. Default: 'today'.",
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to cockpit metrics/models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and aggregate digest metrics across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
        company_cursor: {
          type: "string",
          description:
            "A cursor minted by odoo_switch_company; resolves to the company scope it was minted with, without repeating company_id. Mutually exclusive with company_id.",
        },
      },
    },
  },
  {
    name: "odoo_nl_search",
    description:
      "Find Odoo records using natural language — no model names or domain filters needed. " +
      "Supports 9 entity types: invoices/bills, sale orders, purchase orders, CRM opportunities, deliveries/shipments, customers, vendors, products, and employees. " +
      "Understands status keywords (overdue, paid, confirmed, pending, cancelled), partner/name filters (e.g. 'for TechCorp'), " +
      "time windows (today, this week, last 7 days), and amount filters (above 10000, under 5k). " +
      "Examples: 'overdue invoices for TechCorp', 'confirmed sale orders this week above 5000', 'pending purchase orders from Globant', 'CRM opportunities won this month'.",
    inputSchema: {
      type: "object",
      required: ["query"],
      properties: {
        query: {
          type: "string",
          description:
            "Natural language description of the records to find. Examples: 'overdue invoices', 'confirmed sale orders for Acme Corp this week', 'pending deliveries', 'products below 100'.",
        },
        limit: {
          type: "integer",
          description: "Max records to return (default 20, max 100).",
          default: 20,
        },
        fields: {
          type: "array",
          items: { type: "string" },
          description: "Additional Odoo field names to include beyond the entity defaults.",
        },
        company_id: {
          type: "integer",
          description:
            "Search a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and search across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_entity_summary",
    description:
      "Deep-dive summary for a single Odoo record — the 'inspect one' complement to odoo_nl_search. " +
      "Returns all key fields, counts of related records (order lines, deliveries, invoices, etc.), and recommended next-step actions. " +
      "Accepts entity aliases so you don't need to know the Odoo model name: " +
      "'invoice'/'bill' → account.move, 'sale_order' → sale.order, 'purchase_order' → purchase.order, " +
      "'opportunity'/'lead' → crm.lead, 'delivery'/'shipment' → stock.picking, " +
      "'customer'/'vendor'/'partner' → res.partner, 'product' → product.product, 'employee' → hr.employee. " +
      "Typical workflow: call odoo_nl_search to find matching records, then call odoo_entity_summary with the returned id to inspect the most relevant one.",
    inputSchema: {
      type: "object",
      required: ["model", "id"],
      properties: {
        model: {
          type: "string",
          description:
            "Odoo model name (e.g. 'sale.order', 'account.move') or entity alias ('invoice', 'sale_order', 'opportunity', 'delivery', 'customer', 'product', 'employee').",
        },
        id: {
          type: "integer",
          description: "Integer ID of the record to inspect (from nl_search results or a prior search_read).",
        },
        fields: {
          type: "array",
          items: { type: "string" },
          description: "Additional Odoo field names to include beyond the entity-specific key fields.",
        },
        company_id: {
          type: "integer",
          description:
            "Inspect the record as if scoped to a specific res.company id instead of the caller's active company. Only applies to models with a company_id field; a record belonging to a different company reports not_found.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_entity_timeline",
    description:
      "Ordered API-layer event history for a single Odoo record. " +
      "Completes the entity inspection story: odoo_nl_search (find) → odoo_entity_summary (current state) → odoo_entity_timeline (what changed and when). " +
      "Returns agentic.request.log entries that reference this record — writes, reads, execute_plan runs — ordered newest-first. " +
      "Accepts the same model aliases as odoo_entity_summary. " +
      "Optional: 'limit' (default 20, max 100), 'since'/'until' ISO-8601 timestamps to narrow the window, 'include_payloads' to get raw JSON. " +
      "Same company_id/all_companies scoping contract as odoo_entity_summary: a record belonging to a different company reports not_found. " +
      "Note: covers API-layer changes only; direct Odoo UI edits or DB changes are not in the audit log.",
    inputSchema: {
      type: "object",
      required: ["model", "id"],
      properties: {
        model: {
          type: "string",
          description:
            "Odoo model name (e.g. 'sale.order') or entity alias ('invoice', 'sale_order', 'opportunity', 'delivery', 'customer', 'product', 'employee').",
        },
        id: {
          type: "integer",
          description: "Integer ID of the record whose API history to retrieve.",
        },
        limit: {
          type: "integer",
          description: "Max timeline entries to return (default 20, max 100).",
          default: 20,
        },
        since: {
          type: "string",
          description: "ISO-8601 timestamp — only events at or after this time.",
        },
        until: {
          type: "string",
          description: "ISO-8601 timestamp — only events at or before this time.",
        },
        include_payloads: {
          type: "boolean",
          description: "Include raw payload and response JSON in each timeline entry.",
          default: false,
        },
        company_id: {
          type: "integer",
          description:
            "Inspect the record's timeline as if scoped to a specific res.company id instead of the caller's active company. Only applies to models with a company_id field; a record belonging to a different company reports not_found.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_batch_entity_summary",
    description:
      "Bulk entity summary: inspect up to 20 Odoo records in a single call. " +
      "Eliminates N serial odoo_entity_summary calls after odoo_nl_search returns a list. " +
      "Pass 'entities': an array of {model, id} objects (same model aliases accepted as in odoo_entity_summary). " +
      "Optional 'fields' array adds extra Odoo field names to every record. " +
      "Returns 'results': one entry per input — ok=true with full entity_summary data, or ok=false with error detail. " +
      "Typical workflow: odoo_nl_search → odoo_batch_entity_summary with all returned ids → inspect all at once.",
    inputSchema: {
      type: "object",
      required: ["entities"],
      properties: {
        entities: {
          type: "array",
          description:
            "List of records to inspect. Each item must have 'model' (Odoo model name or alias) and 'id' (integer). Max 20 items.",
          items: {
            type: "object",
            required: ["model", "id"],
            properties: {
              model: {
                type: "string",
                description:
                  "Odoo model name (e.g. 'sale.order') or alias ('invoice', 'opportunity', 'delivery', 'customer', 'product', 'employee').",
              },
              id: {
                type: "integer",
                description: "Integer record ID.",
              },
            },
          },
          maxItems: 20,
        },
        fields: {
          type: "array",
          items: { type: "string" },
          description:
            "Extra Odoo field names to include in every record (in addition to the default key fields).",
        },
        company_id: {
          type: "integer",
          description:
            "Resolve one company scope for the whole batch instead of the caller's active company. Only applies per-entity to models with a company_id field; a record belonging to a different company reports not_found.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping for the whole batch (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
      },
    },
  },
  {
    name: "odoo_watchlist",
    description:
      "Persistent record-change subscriptions for agent loops. " +
      "Subscribe to specific Odoo records and get notified when they change. " +
      "Actions: 'subscribe' (model+id, optional label/fields list), " +
      "'unsubscribe' (watch_id), 'list' (all active watches), " +
      "'check' (poll all active watches for write_date changes since last check; returns hits). " +
      "Use check at the start of each agent loop turn to detect changes without N sequential entity_summary calls.",
    inputSchema: {
      type: "object",
      properties: {
        action: {
          type: "string",
          enum: ["subscribe", "unsubscribe", "list", "check"],
          description: "Operation to perform.",
        },
        model: {
          type: "string",
          description:
            "Odoo model name or alias (e.g. 'sale.order', 'invoice'). Required for subscribe.",
        },
        id: {
          type: "integer",
          description: "Record ID to watch. Required for subscribe.",
        },
        label: {
          type: "string",
          description: "Human-readable label for this watch (optional for subscribe).",
        },
        fields: {
          type: "array",
          items: { type: "string" },
          description: "Extra field names to return in check hits (optional for subscribe).",
        },
        watch_id: {
          type: "integer",
          description: "Watch ID returned by subscribe. Required for unsubscribe.",
        },
        since: {
          type: "string",
          description:
            "ISO-8601 timestamp override for check. Overrides per-watch last_checked_at for all watches in this call.",
        },
        label_contains: {
          type: "string",
          description:
            "Case-insensitive substring match against each watch's label. Optional for 'list', ignored otherwise.",
        },
      },
      required: ["action"],
    },
  },
  {
    name: "odoo_context_primer",
    description:
      "Ultra-fast session handshake in one call. " +
      "Combines agent_context (capabilities + snapshot + events), " +
      "agent_digest (ranked alerts + recommendations + narrative headline/briefing), " +
      "and the top pending approvals with their full operation plans plus entity summaries " +
      "for the Odoo records those write operations target. " +
      "Replaces 5+ sequential calls at session start. " +
      "Use this as the first call in every new agent session to prime context before taking action.",
    inputSchema: {
      type: "object",
      properties: {
        since: {
          type: "string",
          description:
            "ISO-8601 timestamp cursor. Only events after this time are returned. " +
            "Pass next_since from the previous response for incremental refreshes.",
        },
        period: {
          type: "string",
          enum: ["today", "week", "month"],
          description: "Time window for digest alerts (default: today).",
        },
        max_approvals: {
          type: "integer",
          description:
            "How many top pending approvals to deep-dive, including their operations and entity summaries (default 3, max 5).",
        },
        company_id: {
          type: "integer",
          description:
            "Inspect a specific res.company id instead of the caller's active company. Only applies to models with a company_id field.",
        },
        all_companies: {
          type: "boolean",
          description:
            "Set true to disable company scoping and count records across every company (diagnostic escape hatch; default is scoped to the active company).",
          default: false,
        },
        company_cursor: {
          type: "string",
          description:
            "A cursor minted by odoo_switch_company; resolves to the company scope it was minted with, without repeating company_id. Mutually exclusive with company_id.",
        },
      },
      required: [],
    },
  },
  {
    name: "odoo_diff_summary",
    description:
      "Compare two historical business_snapshot calls and get a structured narrative diff. " +
      "Defaults to comparing the two most recent successful business_snapshot calls, so it works " +
      "with no arguments once business_snapshot has been called at least twice. " +
      "Returns which ERP domain record counts changed (with from/to counts and delta), net count " +
      "delta, installed-module additions/removals, and a one-paragraph narrative summary. " +
      "Use to answer 'what changed in the business since last time I checked' without re-deriving " +
      "the diff yourself from two raw snapshots.",
    inputSchema: {
      type: "object",
      properties: {
        to_id: {
          type: "integer",
          description:
            "agentic.request.log id of the newer business_snapshot call to compare to (default: the most recent one).",
        },
        from_id: {
          type: "integer",
          description:
            "agentic.request.log id of the older business_snapshot call to compare from (default: the second most recent one).",
        },
        from_days_ago: {
          type: "integer",
          description:
            "Instead of from_id, pick the snapshot closest to (now - N days) as the comparison baseline.",
        },
        company_id: {
          type: "integer",
          description:
            "Restrict the comparison to snapshots captured while scoped to this company. By default, " +
            "diff_summary compares the two most recent snapshots regardless of which company they were " +
            "scoped to (a cross-company mismatch is flagged in company_scope_mismatch, not blocked); " +
            "pass company_id to only consider snapshot history for one specific company.",
        },
      },
      required: [],
    },
  },
  {
    name: "odoo_saas_onboarding",
    description:
      "Map a free-text description of what a customer/business needs to a recommended set of " +
      "Odoo modules (Sales, Purchasing, Inventory, Accounting, CRM, Projects, HR, Manufacturing). " +
      "Cross-references against currently installed modules so the response separates gaps " +
      "(recommended but not installed) from coverage already in place. Rule-based keyword " +
      "matching, no side effects — does not install or change anything. Use this to turn a " +
      "customer's stated needs ('we sell products and need to track inventory and invoice " +
      "customers') into a concrete module checklist before onboarding.",
    inputSchema: {
      type: "object",
      properties: {
        intent: {
          type: "string",
          description: "Free-text description of what the business needs to do with the ERP.",
        },
        goals: {
          type: "array",
          items: { type: "string" },
          description: "Optional list of short goal phrases, combined with intent for matching.",
        },
      },
      required: [],
    },
  },
  {
    name: "odoo_module_install",
    description:
      "Request installation of Odoo module(s) (technical names, e.g. from odoo_saas_onboarding's " +
      "install_order) behind a durable approval gate. Without a valid approved approval_reference, " +
      "creates an AHR-... approval request and returns status 'submitted_for_approval' — an Odoo " +
      "operator must approve it first. Once approved, call again with the same modules, approved: " +
      "true, and the approval_reference. Even then, execution only runs if the server operator has " +
      "enabled it (AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL=1); otherwise returns " +
      "'approved_execution_disabled' and the approval stays valid for a human to finish via the Odoo " +
      "Apps menu. Admin permission profile only — module installs change the shared database for " +
      "every user and are not cleanly reversible. On the approved execution call, pass async: true to " +
      "schedule the install as a one-shot ir.cron job (returns 'install_scheduled') instead of running " +
      "it inline in the HTTP request — recommended, since button_immediate_install() commits the " +
      "transaction and reloads the Odoo registry. Pass dry_run: true on the approved execution call to " +
      "validate the approval and preview exactly which modules would be installed (status 'dry_run') " +
      "without changing any module state, scheduling a cron job, or requiring " +
      "AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL to be set.",
    inputSchema: {
      type: "object",
      properties: {
        modules: {
          type: "array",
          items: { type: "string" },
          description: "Technical Odoo module names to install (max 5), e.g. ['mrp', 'purchase'].",
        },
        approved: {
          type: "boolean",
          description: "Set true along with approval_reference to attempt execution of an already-approved request.",
        },
        approval_reference: {
          type: "string",
          description: "An AHR-... reference returned by a prior submitted_for_approval response, once approved.",
        },
        async: {
          type: "boolean",
          description:
            "On the approved execution call, schedule the install via ir.cron instead of running it " +
            "synchronously inline. Recommended for production use.",
        },
        dry_run: {
          type: "boolean",
          description:
            "On the approved execution call, preview what would be installed instead of actually " +
            "installing — no module state change, no cron job, no AGENTIC_HEADLESS_ALLOW_MODULE_INSTALL " +
            "requirement.",
        },
        requested_by: { type: "string" },
        approval_note: { type: "string" },
      },
      required: ["modules"],
    },
  },
  {
    name: "odoo_module_install_status",
    description:
      "Poll the status of a module install requested via odoo_module_install. Pass the AHR-... " +
      "approval_reference it returned. Read-only, no side effects. Reports the approval request's " +
      "status (pending_approval / approved_not_scheduled / scheduled_pending / scheduled_failed_retrying " +
      "/ scheduled_failed_deactivated / scheduled_completed_unconfirmed / consumed / rejected / " +
      "cancelled). When module_install was called with async: true, also surfaces the scheduled " +
      "ir.cron job's own failure_count and first_failure_date, so a failed background install is " +
      "visible instead of the caller waiting forever on silence.",
    inputSchema: {
      type: "object",
      properties: {
        approval_reference: {
          type: "string",
          description: "The AHR-... reference returned by odoo_module_install.",
        },
      },
      required: ["approval_reference"],
    },
  },
  {
    name: "odoo_multi_company_readiness",
    description:
      "Read-only diagnostic: lists every res.company record, reports whether more than one is active, " +
      "which tracked ERP models carry a company_id field, and flags the current gap that every " +
      "comprehension/read endpoint in this addon queries via sudo() without a company_id filter (so " +
      "multi-company installs get cross-company data mixed into every response today). No side effects.",
    inputSchema: { type: "object", properties: {}, required: [] },
  },
  {
    name: "odoo_switch_company",
    description:
      "Mint a short-lived company_cursor: closes the 'session-level company switching' gap " +
      "odoo_multi_company_readiness used to name. Send company_id (or all_companies: true) and get back " +
      "an opaque cursor string, valid for ttl_seconds (default 900s) and bound to the bearer token that " +
      "requested it. Validates the target company against AGENTIC_HEADLESS_COMPANY_ALLOWLIST the same way " +
      "resolve_company_scope validates an explicit company_id, so the cursor can never grant more access. " +
      "Echo the returned cursor back as 'company_cursor' in the arguments of any company-scoped tool " +
      "(business_snapshot, business_events, business_cockpit, audit_logs, audit_query, agent_context, " +
      "agent_digest, nl_search, entity_summary, batch_entity_summary, context_primer, entity_timeline, " +
      "events_poll, watchlist, approval_requests, diff_summary) instead of repeating company_id on every " +
      "call. No side effects.",
    inputSchema: {
      type: "object",
      properties: {
        company_id: {
          type: "integer",
          description: "The res.company id to scope future calls to. Omit when using all_companies.",
        },
        all_companies: {
          type: "boolean",
          description: "Mint a cursor that opts out of company scoping entirely, instead of company_id.",
        },
      },
      required: [],
    },
  },
  {
    name: "odoo_prune_audit_logs",
    description:
      "Enforce the retention_policy.expired_count diagnostic already surfaced by odoo_audit_logs / " +
      "odoo_audit_query by actually deleting agentic.request.log rows older than retention_days " +
      "(default 90, clamped 7-3650). Without a valid approved approval_reference, creates a durable " +
      "AHR-... approval request with the expired count and a sample of the oldest matching rows for " +
      "operator review, and returns status 'submitted_for_approval'. Once approved, call again with the " +
      "same retention_days, approved: true, and the approval_reference to execute the deletion — the " +
      "cutoff is recomputed from retention_days at execution time, so rows that aged past the window " +
      "between submission and approval are also deleted. Admin permission profile only. Deletion is " +
      "permanent; there is no undo.",
    inputSchema: {
      type: "object",
      properties: {
        retention_days: {
          type: "integer",
          description: "Delete rows older than this many days (default 90, clamped 7-3650).",
        },
        approved: {
          type: "boolean",
          description: "Set true along with approval_reference to attempt execution of an already-approved request.",
        },
        approval_reference: {
          type: "string",
          description: "An AHR-... reference returned by a prior submitted_for_approval response, once approved.",
        },
        requested_by: { type: "string" },
        approval_note: { type: "string" },
      },
      required: [],
    },
  },
];

// ── Odoo API client ───────────────────────────────────────────────────────────

async function callOdoo(path, body = {}) {
  const url = `${ODOO_BASE_URL}${path}`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${API_KEY}`,
      "X-Agentic-Profile": AGENTIC_PROFILE,
    },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return { ok: false, error: "parse_error", raw: text };
  }
}

async function callOdooGet(path) {
  const url = `${ODOO_BASE_URL}${path}`;
  const res = await fetch(url, {
    method: "GET",
    headers: {
      Authorization: `Bearer ${API_KEY}`,
      "X-Agentic-Profile": AGENTIC_PROFILE,
    },
  });
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return { ok: false, error: "parse_error", raw: text };
  }
}

// Fetch the SSE stream endpoint (single-poll, no sleep) and parse events from it.
// Returns { ok, events, next_since, connected_at, raw_event_count }.
async function callOdooEventsStream(since, domains, companyId, allCompanies, companyCursor) {
  const params = new URLSearchParams({ max_polls: "1" });
  if (since) params.set("since", since);
  if (domains) params.set("domains", domains);
  if (companyId !== undefined && companyId !== null) params.set("company_id", String(companyId));
  if (allCompanies !== undefined && allCompanies !== null) params.set("all_companies", String(allCompanies));
  if (companyCursor !== undefined && companyCursor !== null) params.set("company_cursor", String(companyCursor));
  const url = `${ODOO_BASE_URL}/agentic/v1/events/stream?${params}`;
  let text;
  try {
    const res = await fetch(url, {
      method: "GET",
      headers: {
        Authorization: `Bearer ${API_KEY}`,
        "X-Agentic-Profile": AGENTIC_PROFILE,
        Accept: "text/event-stream",
      },
    });
    text = await res.text();
  } catch (err) {
    return { ok: false, error: String(err) };
  }

  // The route returns a plain route-level JSON error (not an SSE stream) when
  // auth fails or resolve_company_scope() rejects the request before the
  // generator starts (e.g. a malformed `company_cursor`) -- that body has no
  // "event: "/"data: " SSE framing at all. Without this check the parser
  // below silently finds zero events and reports a hollow ok:true success
  // instead of forwarding the real error (e.g. invalid_company_cursor).
  if (!text.includes("event: ")) {
    try {
      const parsed = JSON.parse(text);
      if (parsed && parsed.ok === false) return parsed;
    } catch {
      // Not JSON either -- fall through to the SSE parser below, which will
      // simply find no events.
    }
  }

  // Parse SSE text: each event block is separated by blank lines.
  const events = [];
  let nextSince = null;
  let connectedAt = null;
  let lastEventId = null;
  let companyScope = null;

  const blocks = text.split(/\n\n/);
  for (const block of blocks) {
    const lines = block.split(/\n/);
    let eventType = "message";
    let dataStr = null;
    let idStr = null;
    for (const line of lines) {
      if (line.startsWith("event: ")) eventType = line.slice(7).trim();
      else if (line.startsWith("data: ")) dataStr = line.slice(6).trim();
      else if (line.startsWith("id: ")) idStr = line.slice(4).trim();
    }
    if (!dataStr) continue;
    try {
      const payload = JSON.parse(dataStr);
      if (idStr) lastEventId = idStr;
      if (eventType === "connected") {
        connectedAt = payload.since;
        companyScope = payload.company_scope || null;
      } else if (eventType === "business_event") {
        events.push(payload);
      } else if (eventType === "stream_end") {
        nextSince = payload.since;
      }
    } catch {
      // ignore unparseable SSE blocks
    }
  }

  if (!nextSince && lastEventId) nextSince = lastEventId;

  return {
    ok: true,
    since: connectedAt,
    next_since: nextSince,
    event_count: events.length,
    events,
    company_scope: companyScope,
  };
}

// ── Tool dispatch ─────────────────────────────────────────────────────────────

async function callTool(name, args) {
  switch (name) {
    case "odoo_business_snapshot":
      return callOdoo("/agentic/v1/business_snapshot", args);

    case "odoo_business_events":
      return callOdoo("/agentic/v1/business_events", args);

    case "odoo_business_cockpit":
      return callOdoo("/agentic/v1/business_cockpit", args);

    case "odoo_action_plan":
      return callOdoo("/agentic/v1/action_plan", args);

    case "odoo_plan_and_submit":
      return callOdoo("/agentic/v1/plan_and_submit", args);

    case "odoo_execute_plan":
      return callOdoo("/agentic/v1/execute_plan", args);

    case "odoo_approval_requests": {
      const { action = "list", status_filter = "pending", ...rest } = args;
      if (action === "list") {
        const status = status_filter === "all" ? undefined : status_filter;
        return callOdoo("/agentic/v1/approval_requests", { action, status, ...rest });
      }
      return callOdoo("/agentic/v1/approval_requests", { action, ...rest });
    }

    case "odoo_audit_logs":
      return callOdoo("/agentic/v1/audit_logs", args);

    case "odoo_risk_classification":
      return callOdoo("/agentic/v1/risk_classification", args);

    case "odoo_permission_profiles":
      return callOdoo("/agentic/v1/permission_profiles", {});

    case "odoo_capabilities":
      return callOdoo("/agentic/v1/capabilities", {});

    case "odoo_okf_bundle":
      return callOdoo("/agentic/v1/okf_bundle", {});

    case "odoo_audit_query":
      return callOdoo("/agentic/v1/audit_query", args);

    case "odoo_events_poll":
      return callOdooEventsStream(
        args.since,
        args.domains,
        args.company_id,
        args.all_companies,
        args.company_cursor,
      );

    case "odoo_agent_context": {
      const contextBody = {};
      if (args.since) contextBody.since = args.since;
      if (args.company_id !== undefined) contextBody.company_id = args.company_id;
      if (args.all_companies !== undefined) contextBody.all_companies = args.all_companies;
      if (args.company_cursor !== undefined) contextBody.company_cursor = args.company_cursor;
      return callOdoo("/agentic/v1/agent_context", contextBody);
    }

    case "odoo_agent_digest": {
      const digestBody = {};
      if (args.period) digestBody.period = args.period;
      if (args.company_id !== undefined) digestBody.company_id = args.company_id;
      if (args.all_companies !== undefined) digestBody.all_companies = args.all_companies;
      if (args.company_cursor !== undefined) digestBody.company_cursor = args.company_cursor;
      return callOdoo("/agentic/v1/agent_digest", digestBody);
    }

    case "odoo_nl_search":
      return callOdoo("/agentic/v1/nl_search", args);

    case "odoo_entity_summary":
      return callOdoo("/agentic/v1/entity_summary", args);

    case "odoo_entity_timeline":
      return callOdoo("/agentic/v1/entity_timeline", args);

    case "odoo_batch_entity_summary":
      return callOdoo("/agentic/v1/batch_entity_summary", args);

    case "odoo_watchlist":
      return callOdoo("/agentic/v1/watchlist", args);

    case "odoo_context_primer": {
      const body = {};
      if (args.since) body.since = args.since;
      if (args.period) body.period = args.period;
      if (args.max_approvals !== undefined) body.max_approvals = args.max_approvals;
      if (args.company_id !== undefined) body.company_id = args.company_id;
      if (args.all_companies !== undefined) body.all_companies = args.all_companies;
      if (args.company_cursor !== undefined) body.company_cursor = args.company_cursor;
      return callOdoo("/agentic/v1/context_primer", body);
    }

    case "odoo_diff_summary": {
      const body = {};
      if (args.to_id !== undefined) body.to_id = args.to_id;
      if (args.from_id !== undefined) body.from_id = args.from_id;
      if (args.from_days_ago !== undefined) body.from_days_ago = args.from_days_ago;
      if (args.company_id !== undefined) body.company_id = args.company_id;
      if (args.company_cursor !== undefined) body.company_cursor = args.company_cursor;
      return callOdoo("/agentic/v1/diff_summary", body);
    }

    case "odoo_saas_onboarding": {
      const body = {};
      if (args.intent !== undefined) body.intent = args.intent;
      if (args.goals !== undefined) body.goals = args.goals;
      return callOdoo("/agentic/v1/saas_onboarding", body);
    }

    case "odoo_module_install": {
      const body = { modules: args.modules };
      if (args.approved !== undefined) body.approved = args.approved;
      if (args.approval_reference !== undefined) body.approval_reference = args.approval_reference;
      if (args.async !== undefined) body.async = args.async;
      if (args.dry_run !== undefined) body.dry_run = args.dry_run;
      if (args.requested_by !== undefined) body.requested_by = args.requested_by;
      if (args.approval_note !== undefined) body.approval_note = args.approval_note;
      return callOdoo("/agentic/v1/module_install", body);
    }

    case "odoo_module_install_status":
      return callOdoo("/agentic/v1/module_install_status", { approval_reference: args.approval_reference });

    case "odoo_multi_company_readiness":
      return callOdoo("/agentic/v1/multi_company_readiness", {});

    case "odoo_switch_company": {
      const body = {};
      if (args.company_id !== undefined) body.company_id = args.company_id;
      if (args.all_companies !== undefined) body.all_companies = args.all_companies;
      return callOdoo("/agentic/v1/switch_company", body);
    }

    case "odoo_prune_audit_logs": {
      const body = {};
      if (args.retention_days !== undefined) body.retention_days = args.retention_days;
      if (args.approved !== undefined) body.approved = args.approved;
      if (args.approval_reference !== undefined) body.approval_reference = args.approval_reference;
      if (args.requested_by !== undefined) body.requested_by = args.requested_by;
      if (args.approval_note !== undefined) body.approval_note = args.approval_note;
      return callOdoo("/agentic/v1/prune_audit_logs", body);
    }

    default:
      return { error: `Unknown tool: ${name}` };
  }
}

// ── MCP JSON-RPC protocol ─────────────────────────────────────────────────────

function mcp_response(id, result) {
  return JSON.stringify({ jsonrpc: "2.0", id, result });
}

function mcp_error(id, code, message) {
  return JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } });
}

async function handleMessage(msg) {
  let req;
  try {
    req = JSON.parse(msg);
  } catch {
    return mcp_error(null, -32700, "Parse error");
  }

  const { id, method, params = {} } = req;

  if (method === "initialize") {
    return mcp_response(id, {
      protocolVersion: "2024-11-05",
      capabilities: { tools: {} },
      serverInfo: {
        name: "odoo-agentic-headless",
        version: "19.0.1.70.0",
        description: "Odoo Agentic Headless API — GEAI-native ERP tools",
      },
    });
  }

  if (method === "notifications/initialized") {
    return null;
  }

  if (method === "tools/list") {
    return mcp_response(id, { tools: TOOLS });
  }

  if (method === "tools/call") {
    const { name, arguments: args = {} } = params;
    try {
      const result = await callTool(name, args);
      return mcp_response(id, {
        content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
      });
    } catch (err) {
      return mcp_response(id, {
        content: [{ type: "text", text: JSON.stringify({ error: err.message }) }],
        isError: true,
      });
    }
  }

  return mcp_error(id, -32601, `Method not found: ${method}`);
}

// ── Stdio transport (standard MCP) ───────────────────────────────────────────

const rl = createInterface({ input: process.stdin, terminal: false });

rl.on("line", async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  const response = await handleMessage(trimmed);
  if (response) {
    process.stdout.write(response + "\n");
  }
});

rl.on("close", () => process.exit(0));

process.stderr.write(
  `[odoo-mcp] Odoo Agentic Headless MCP server ready. Profile: ${AGENTIC_PROFILE}\n`
);
