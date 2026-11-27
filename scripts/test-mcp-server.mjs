#!/usr/bin/env node
// Black-box dispatch tests for scripts/mcp-server.js.
//
// Why: scripts/check-endpoint-sync.py only diffs tool *names* between
// controllers/main.py and mcp-server.js textually. The actual stdio JSON-RPC
// protocol handling (handleMessage) and the callTool dispatch/argument-shaping
// logic (e.g. odoo_approval_requests' status_filter="all" -> status=undefined
// rewrite, the per-tool "only forward defined fields" body builders) had zero
// runtime coverage — the AH-0184-0189 dispatch-coverage thread closed every
// Python controller route but explicitly flagged this gap as still open
// (BACKLOG.md daily notes 2026-10-18/19). AH-0219 closed the last two tools
// that had zero coverage in this file (odoo_permission_profiles,
// odoo_risk_classification) found by diffing the 29 tools/list entries
// against the ones actually exercised below.
//
// This spawns the real server as a child process (exactly how an MCP client
// talks to it: newline-delimited JSON-RPC over stdin/stdout) against the
// already-running dev Odoo container, so it exercises the real stdio
// transport, not just an imported function.
//
// Usage:
//   ODOO_BASE_URL=http://localhost:8069 ODOO_AGENTIC_API_KEY=dev-agentic-key \
//     node scripts/test-mcp-server.mjs
//
// Exits non-zero on any failed assertion.

import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import path from "node:path";

const SERVER_PATH = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "mcp-server.js"
);
const ODOO_BASE_URL = process.env.ODOO_BASE_URL || "http://localhost:8069";
const API_KEY = process.env.ODOO_AGENTIC_API_KEY || "dev-agentic-key";

let passed = 0;
let failed = 0;

function ok(desc, cond, detail) {
  if (cond) {
    passed += 1;
    console.log(`  ok  - ${desc}`);
  } else {
    failed += 1;
    console.log(`  FAIL - ${desc}${detail ? `: ${detail}` : ""}`);
  }
}

class McpClient {
  constructor() {
    this.proc = spawn(process.execPath, [SERVER_PATH], {
      env: { ...process.env, ODOO_BASE_URL, ODOO_AGENTIC_API_KEY: API_KEY },
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.rl = createInterface({ input: this.proc.stdout, terminal: false });
    this.pending = new Map();
    this.unexpectedLines = [];
    this.stderr = "";
    this.proc.stderr.on("data", (chunk) => {
      this.stderr += chunk.toString();
    });
    this.rl.on("line", (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let msg;
      try {
        msg = JSON.parse(trimmed);
      } catch {
        this.unexpectedLines.push(trimmed);
        return;
      }
      const resolver = this.pending.get(msg.id);
      if (resolver) {
        this.pending.delete(msg.id);
        resolver(msg);
      } else {
        this.unexpectedLines.push(trimmed);
      }
    });
  }

  // Sends a JSON-RPC request and waits for the matching response by id.
  request(method, params, id) {
    const reqId = id ?? `t${Math.random().toString(36).slice(2)}`;
    const payload = { jsonrpc: "2.0", id: reqId, method, params };
    return new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error(`timeout waiting for response to ${method} (id=${reqId})`)),
        15000
      );
      this.pending.set(reqId, (msg) => {
        clearTimeout(timer);
        resolve(msg);
      });
      this.proc.stdin.write(JSON.stringify(payload) + "\n");
    });
  }

  // Sends a raw line with no JSON-RPC envelope (e.g. malformed input) and
  // waits briefly for any response.
  async sendRawAndWait(line, waitMs = 1000) {
    const before = [];
    const handler = (l) => before.push(l.trim());
    this.rl.on("line", handler);
    this.proc.stdin.write(line + "\n");
    await new Promise((r) => setTimeout(r, waitMs));
    this.rl.off("line", handler);
    return before.filter(Boolean);
  }

  // Sends a notification (no id -> no response expected).
  notify(method, params) {
    this.proc.stdin.write(JSON.stringify({ jsonrpc: "2.0", method, params }) + "\n");
  }

  close() {
    this.proc.stdin.end();
    this.rl.close();
    this.proc.kill();
  }
}

function parseToolCallText(msg) {
  const text = msg.result?.content?.[0]?.text;
  if (text === undefined) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

async function main() {
  const client = new McpClient();

  try {
    // 1. initialize
    const init = await client.request("initialize", {});
    ok("initialize returns protocolVersion", typeof init.result?.protocolVersion === "string");
    ok(
      "initialize serverInfo.name is odoo-agentic-headless",
      init.result?.serverInfo?.name === "odoo-agentic-headless"
    );

    // 2. notifications/initialized must produce no reply at all
    const before = client.unexpectedLines.length;
    client.notify("notifications/initialized", {});
    await new Promise((r) => setTimeout(r, 300));
    ok(
      "notifications/initialized produces no stdout line",
      client.unexpectedLines.length === before
    );

    // 3. tools/list
    const list = await client.request("tools/list", {});
    const tools = list.result?.tools || [];
    ok("tools/list returns an array", Array.isArray(tools));
    ok("tools/list returns exactly 29 tools", tools.length === 29, `got ${tools.length}`);
    const names = new Set(tools.map((t) => t.name));
    for (const expected of [
      "odoo_capabilities",
      "odoo_switch_company",
      "odoo_module_install_status",
      "odoo_prune_audit_logs",
      "odoo_plan_and_submit",
      "odoo_watchlist",
    ]) {
      ok(`tools/list includes ${expected}`, names.has(expected));
    }
    // Every tool must have a usable JSON schema shape.
    const badSchema = tools.find(
      (t) => !t.inputSchema || t.inputSchema.type !== "object" || !t.description
    );
    ok("every tool has a description and an object inputSchema", !badSchema, badSchema?.name);

    // 4. unknown tool name dispatches to the default branch (plain {error}
    // value, not a thrown exception) -> isError must be absent/false.
    const unknown = await client.request("tools/call", {
      name: "odoo_definitely_not_a_real_tool",
      arguments: {},
    });
    const unknownBody = parseToolCallText(unknown);
    ok(
      "unknown tool returns an 'Unknown tool' error payload",
      unknownBody?.error === "Unknown tool: odoo_definitely_not_a_real_tool",
      JSON.stringify(unknownBody)
    );
    ok("unknown tool response is not flagged isError", !unknown.result?.isError);

    // 5. a real, argument-free call against the live Odoo dev container
    const caps = await client.request("tools/call", { name: "odoo_capabilities", arguments: {} });
    const capsBody = parseToolCallText(caps);
    ok(
      "odoo_capabilities round-trips to a real ok:true response",
      capsBody?.ok === true,
      JSON.stringify(capsBody)
    );

    // 6. odoo_approval_requests argument-shaping: status_filter "all" must
    // drop the status filter entirely (not forward the literal string "all"
    // to Odoo, which has no such status value).
    const allApprovals = await client.request("tools/call", {
      name: "odoo_approval_requests",
      arguments: { action: "list", status_filter: "all" },
    });
    const allBody = parseToolCallText(allApprovals);
    ok(
      "odoo_approval_requests status_filter=all round-trips ok",
      allBody?.ok === true,
      JSON.stringify(allBody)
    );

    // 7. odoo_agent_context argument-shaping: company_id is only forwarded
    // when defined (`if (args.company_id !== undefined) body.company_id = ...`).
    // An explicit, invalid company_id must reach Odoo's own validation
    // (resolve_company_scope's invalid_company_id, 400) -- proving the field
    // is actually threaded through, not silently dropped.
    const agentContextBad = await client.request("tools/call", {
      name: "odoo_agent_context",
      arguments: { company_id: -1 },
    });
    const agentContextBadBody = parseToolCallText(agentContextBad);
    ok(
      "odoo_agent_context forwards company_id -> invalid_company_id",
      agentContextBadBody?.ok === false && agentContextBadBody?.error?.code === "invalid_company_id",
      JSON.stringify(agentContextBadBody)
    );

    // 8. odoo_context_primer argument-shaping: same company_id threading,
    // through a different conditional body builder.
    const contextPrimerBad = await client.request("tools/call", {
      name: "odoo_context_primer",
      arguments: { company_id: -1 },
    });
    const contextPrimerBadBody = parseToolCallText(contextPrimerBad);
    ok(
      "odoo_context_primer forwards company_id -> invalid_company_id",
      contextPrimerBadBody?.ok === false && contextPrimerBadBody?.error?.code === "invalid_company_id",
      JSON.stringify(contextPrimerBadBody)
    );

    // 9. odoo_diff_summary argument-shaping: from_id is only forwarded when
    // defined; a bogus from_id must reach Odoo's from_id_not_found check.
    const diffSummaryBad = await client.request("tools/call", {
      name: "odoo_diff_summary",
      arguments: { from_id: 999999999 },
    });
    const diffSummaryBadBody = parseToolCallText(diffSummaryBad);
    ok(
      "odoo_diff_summary forwards from_id -> from_id_not_found",
      diffSummaryBadBody?.ok === false && diffSummaryBadBody?.error?.code === "from_id_not_found",
      JSON.stringify(diffSummaryBadBody)
    );

    // 10. odoo_saas_onboarding argument-shaping: `goals` (a list, forwarded
    // verbatim) must actually drive the match, not just `intent`.
    const saasOnboarding = await client.request("tools/call", {
      name: "odoo_saas_onboarding",
      arguments: { goals: ["buy from vendor", "procurement of raw materials"] },
    });
    const saasOnboardingBody = parseToolCallText(saasOnboarding);
    ok(
      "odoo_saas_onboarding forwards goals -> matches a module",
      saasOnboardingBody?.ok === true && Array.isArray(saasOnboardingBody?.recommended_modules) &&
        saasOnboardingBody.recommended_modules.length > 0,
      JSON.stringify(saasOnboardingBody)
    );

    // 11. odoo_module_install argument-shaping: the optional fields
    // (approved/approval_reference/async/dry_run/requested_by/approval_note)
    // must not break the already_installed short-circuit when sent alongside
    // a module that needs no approval -- `base` is always installed, so this
    // exercises the body builder without creating a real approval request.
    const moduleInstall = await client.request("tools/call", {
      name: "odoo_module_install",
      arguments: { modules: ["base"], dry_run: true, async: true, approved: false },
    });
    const moduleInstallBody = parseToolCallText(moduleInstall);
    ok(
      "odoo_module_install forwards modules -> already_installed",
      moduleInstallBody?.ok === true && moduleInstallBody?.status === "already_installed",
      JSON.stringify(moduleInstallBody)
    );

    // 12. odoo_prune_audit_logs argument-shaping: retention_days is only
    // forwarded when defined. A very large retention window (clamped to the
    // 3650-day max) should find nothing old enough to prune in this dev
    // database, proving the field reached bounded_retention_days() without
    // creating a real approval request or deleting any rows.
    const pruneAuditLogs = await client.request("tools/call", {
      name: "odoo_prune_audit_logs",
      arguments: { retention_days: 3650 },
    });
    const pruneAuditLogsBody = parseToolCallText(pruneAuditLogs);
    ok(
      "odoo_prune_audit_logs forwards retention_days -> nothing_to_prune",
      pruneAuditLogsBody?.ok === true &&
        pruneAuditLogsBody?.status === "nothing_to_prune" &&
        pruneAuditLogsBody?.retention_days === 3650,
      JSON.stringify(pruneAuditLogsBody)
    );

    // 13. odoo_switch_company argument-shaping: company_id/all_companies are
    // only forwarded when defined (`if (args.company_id !== undefined) ...`).
    // An invalid company_id must reach the route's own validation
    // (invalid_company_id, 400) -- the same threading proof as #7/#8, through
    // yet another conditional body builder.
    const switchCompanyBad = await client.request("tools/call", {
      name: "odoo_switch_company",
      arguments: { company_id: -1 },
    });
    const switchCompanyBadBody = parseToolCallText(switchCompanyBad);
    ok(
      "odoo_switch_company forwards company_id -> invalid_company_id",
      switchCompanyBadBody?.ok === false && switchCompanyBadBody?.error?.code === "invalid_company_id",
      JSON.stringify(switchCompanyBadBody)
    );

    // 14. odoo_agent_digest argument-shaping: period/company_id/all_companies
    // are each only forwarded when defined (`digestBody` in mcp-server.js).
    // An invalid company_id must reach resolve_company_scope's own
    // validation, proving the field is threaded through rather than
    // silently dropped by the conditional builder.
    const agentDigestBad = await client.request("tools/call", {
      name: "odoo_agent_digest",
      arguments: { period: "week", company_id: -1 },
    });
    const agentDigestBadBody = parseToolCallText(agentDigestBad);
    ok(
      "odoo_agent_digest forwards company_id -> invalid_company_id",
      agentDigestBadBody?.ok === false && agentDigestBadBody?.error?.code === "invalid_company_id",
      JSON.stringify(agentDigestBadBody)
    );

    // 15. AH-0214 fixed 5 tools (odoo_agent_context, odoo_agent_digest,
    // odoo_context_primer, odoo_diff_summary, odoo_events_poll) that used to
    // silently drop an echoed company_cursor instead of forwarding it. That
    // fix was only verified by hand (manual curl + stdio smoke test per the
    // BACKLOG.md AH-0214 note) -- no automated regression test asserts the
    // threading, so a future conditional-body-builder edit could silently
    // reintroduce the drop. A bogus (unparseable) company_cursor must reach
    // resolve_company_scope's own verify_company_cursor() check and come
    // back as invalid_company_cursor -- that only happens if the argument
    // actually left the MCP layer; before AH-0214 it would have been
    // dropped and the call would have round-tripped ok:true instead.
    for (const toolName of ["odoo_agent_context", "odoo_context_primer", "odoo_diff_summary"]) {
      const bogusCursor = await client.request("tools/call", {
        name: toolName,
        arguments: { company_cursor: "not-a-real-cursor" },
      });
      const bogusCursorBody = parseToolCallText(bogusCursor);
      ok(
        `${toolName} forwards company_cursor -> invalid_company_cursor`,
        bogusCursorBody?.ok === false && bogusCursorBody?.error?.code === "invalid_company_cursor",
        JSON.stringify(bogusCursorBody)
      );
    }
    const bogusCursorDigest = await client.request("tools/call", {
      name: "odoo_agent_digest",
      arguments: { period: "week", company_cursor: "not-a-real-cursor" },
    });
    const bogusCursorDigestBody = parseToolCallText(bogusCursorDigest);
    ok(
      "odoo_agent_digest forwards company_cursor -> invalid_company_cursor",
      bogusCursorDigestBody?.ok === false &&
        bogusCursorDigestBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(bogusCursorDigestBody)
    );

    // 16. odoo_events_poll had zero coverage in this file at all (it's the
    // one tool that goes through callOdooEventsStream's positional-args
    // helper, not callOdoo's plain JSON body passthrough). A valid
    // company_cursor, minted end-to-end via odoo_switch_company the way a
    // real agent would, must resolve to the same company server-side and
    // surface it on the "connected" SSE event's company_scope -- the same
    // round trip AH-0214's note describes doing by hand.
    const mintedCursor = await client.request("tools/call", {
      name: "odoo_switch_company",
      arguments: { company_id: 1 },
    });
    const mintedCursorBody = parseToolCallText(mintedCursor);
    ok(
      "odoo_switch_company mints a cursor for company_id 1",
      mintedCursorBody?.ok === true && typeof mintedCursorBody?.cursor === "string",
      JSON.stringify(mintedCursorBody)
    );
    if (mintedCursorBody?.cursor) {
      const eventsPollWithCursor = await client.request("tools/call", {
        name: "odoo_events_poll",
        arguments: { max_polls: 1, company_cursor: mintedCursorBody.cursor },
      });
      const eventsPollBody = parseToolCallText(eventsPollWithCursor);
      ok(
        "odoo_events_poll forwards company_cursor -> scoped company_scope",
        eventsPollBody?.ok === true &&
          eventsPollBody?.company_scope?.scoped === true &&
          eventsPollBody?.company_scope?.company_id === 1,
        JSON.stringify(eventsPollBody)
      );
    } else {
      ok("odoo_events_poll forwards company_cursor -> scoped company_scope", false, "no cursor minted");
    }
    const eventsPollBadCursor = await client.request("tools/call", {
      name: "odoo_events_poll",
      arguments: { max_polls: 1, company_cursor: "not-a-real-cursor" },
    });
    const eventsPollBadCursorBody = parseToolCallText(eventsPollBadCursor);
    ok(
      "odoo_events_poll surfaces invalid_company_cursor instead of a hollow ok:true",
      eventsPollBadCursorBody?.ok === false &&
        eventsPollBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(eventsPollBadCursorBody)
    );

    // 16b. odoo_audit_logs, odoo_watchlist and odoo_approval_requests are
    // also on COMPANY_SCOPED_READ_ENDPOINTS server-side (main.py), and
    // odoo_switch_company's tool description was corrected under AH-0214 to
    // name all 16 scoped tools including these three -- but unlike the 5
    // tools AH-0214 fixed, these three forward `args`/`...rest` straight
    // through to callOdoo() rather than building the body field-by-field, so
    // they never had the "drop company_cursor" bug. They also never got an
    // automated regression test proving the passthrough actually reaches
    // resolve_company_scope(), leaving the same blind spot AH-0215's note
    // flagged for the other tools before its fix. odoo_watchlist needs
    // action="check" (the one watchlist action besides "subscribe" that
    // calls resolve_company_scope(); "list" does not).
    const auditLogsBadCursor = await client.request("tools/call", {
      name: "odoo_audit_logs",
      arguments: { company_cursor: "not-a-real-cursor" },
    });
    const auditLogsBadCursorBody = parseToolCallText(auditLogsBadCursor);
    ok(
      "odoo_audit_logs forwards company_cursor -> invalid_company_cursor",
      auditLogsBadCursorBody?.ok === false &&
        auditLogsBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(auditLogsBadCursorBody)
    );

    const approvalRequestsBadCursor = await client.request("tools/call", {
      name: "odoo_approval_requests",
      arguments: { company_cursor: "not-a-real-cursor" },
    });
    const approvalRequestsBadCursorBody = parseToolCallText(approvalRequestsBadCursor);
    ok(
      "odoo_approval_requests forwards company_cursor -> invalid_company_cursor",
      approvalRequestsBadCursorBody?.ok === false &&
        approvalRequestsBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(approvalRequestsBadCursorBody)
    );

    const watchlistBadCursor = await client.request("tools/call", {
      name: "odoo_watchlist",
      arguments: { action: "check", company_cursor: "not-a-real-cursor" },
    });
    const watchlistBadCursorBody = parseToolCallText(watchlistBadCursor);
    ok(
      "odoo_watchlist forwards company_cursor -> invalid_company_cursor",
      watchlistBadCursorBody?.ok === false &&
        watchlistBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(watchlistBadCursorBody)
    );

    // 16c. The remaining COMPANY_SCOPED_READ_ENDPOINTS-backed tools AH-0216's
    // follow-up named as the next target: odoo_business_snapshot,
    // odoo_business_events, odoo_business_cockpit, odoo_audit_query,
    // odoo_nl_search, odoo_entity_summary, odoo_entity_timeline and
    // odoo_batch_entity_summary all forward `args`/`...rest` straight through
    // to callOdoo() (same passthrough shape as the three tools 16b covered),
    // so none of them can have AH-0214's "drop company_cursor" bug — but like
    // those three, they never got an automated proof that the passthrough
    // actually reaches resolve_company_scope(). audit_query/nl_search/
    // entity_summary/entity_timeline/batch_entity_summary each validate a
    // required field (query/model+id/entities) *before* calling
    // resolve_company_scope() in controllers/main.py, so the bogus cursor
    // must be paired with a minimal valid payload or the route would 400 on
    // the missing field first, never reaching the cursor check this test is
    // trying to prove.
    const businessSnapshotBadCursor = await client.request("tools/call", {
      name: "odoo_business_snapshot",
      arguments: { company_cursor: "not-a-real-cursor" },
    });
    const businessSnapshotBadCursorBody = parseToolCallText(businessSnapshotBadCursor);
    ok(
      "odoo_business_snapshot forwards company_cursor -> invalid_company_cursor",
      businessSnapshotBadCursorBody?.ok === false &&
        businessSnapshotBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(businessSnapshotBadCursorBody)
    );

    const businessEventsBadCursor = await client.request("tools/call", {
      name: "odoo_business_events",
      arguments: { company_cursor: "not-a-real-cursor" },
    });
    const businessEventsBadCursorBody = parseToolCallText(businessEventsBadCursor);
    ok(
      "odoo_business_events forwards company_cursor -> invalid_company_cursor",
      businessEventsBadCursorBody?.ok === false &&
        businessEventsBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(businessEventsBadCursorBody)
    );

    const businessCockpitBadCursor = await client.request("tools/call", {
      name: "odoo_business_cockpit",
      arguments: { company_cursor: "not-a-real-cursor" },
    });
    const businessCockpitBadCursorBody = parseToolCallText(businessCockpitBadCursor);
    ok(
      "odoo_business_cockpit forwards company_cursor -> invalid_company_cursor",
      businessCockpitBadCursorBody?.ok === false &&
        businessCockpitBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(businessCockpitBadCursorBody)
    );

    const auditQueryBadCursor = await client.request("tools/call", {
      name: "odoo_audit_query",
      arguments: { query: "today", company_cursor: "not-a-real-cursor" },
    });
    const auditQueryBadCursorBody = parseToolCallText(auditQueryBadCursor);
    ok(
      "odoo_audit_query forwards company_cursor -> invalid_company_cursor",
      auditQueryBadCursorBody?.ok === false &&
        auditQueryBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(auditQueryBadCursorBody)
    );

    const nlSearchBadCursor = await client.request("tools/call", {
      name: "odoo_nl_search",
      arguments: { query: "customers", company_cursor: "not-a-real-cursor" },
    });
    const nlSearchBadCursorBody = parseToolCallText(nlSearchBadCursor);
    ok(
      "odoo_nl_search forwards company_cursor -> invalid_company_cursor",
      nlSearchBadCursorBody?.ok === false &&
        nlSearchBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(nlSearchBadCursorBody)
    );

    const entitySummaryBadCursor = await client.request("tools/call", {
      name: "odoo_entity_summary",
      arguments: { model: "customer", id: 1, company_cursor: "not-a-real-cursor" },
    });
    const entitySummaryBadCursorBody = parseToolCallText(entitySummaryBadCursor);
    ok(
      "odoo_entity_summary forwards company_cursor -> invalid_company_cursor",
      entitySummaryBadCursorBody?.ok === false &&
        entitySummaryBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(entitySummaryBadCursorBody)
    );

    const entityTimelineBadCursor = await client.request("tools/call", {
      name: "odoo_entity_timeline",
      arguments: { model: "customer", id: 1, company_cursor: "not-a-real-cursor" },
    });
    const entityTimelineBadCursorBody = parseToolCallText(entityTimelineBadCursor);
    ok(
      "odoo_entity_timeline forwards company_cursor -> invalid_company_cursor",
      entityTimelineBadCursorBody?.ok === false &&
        entityTimelineBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(entityTimelineBadCursorBody)
    );

    const batchEntitySummaryBadCursor = await client.request("tools/call", {
      name: "odoo_batch_entity_summary",
      arguments: { entities: [{ model: "customer", id: 1 }], company_cursor: "not-a-real-cursor" },
    });
    const batchEntitySummaryBadCursorBody = parseToolCallText(batchEntitySummaryBadCursor);
    ok(
      "odoo_batch_entity_summary forwards company_cursor -> invalid_company_cursor",
      batchEntitySummaryBadCursorBody?.ok === false &&
        batchEntitySummaryBadCursorBody?.error?.code === "invalid_company_cursor",
      JSON.stringify(batchEntitySummaryBadCursorBody)
    );

    // 19. odoo_permission_profiles and odoo_risk_classification had zero
    // dispatch-level coverage in this file: every other tool got exercised at
    // least once across sections 5-16c, but these two were never called here
    // at all (only covered indirectly, at the Python TransactionCase level,
    // via test_permission_profiles.py/test_risk_classifier.py — no proof the
    // MCP stdio layer's dispatch/argument-shaping for them actually works).
    // Both are pure/read-only (no company scoping, no writes), making them
    // safe argument-free/single-call additions.
    const permissionProfiles = await client.request("tools/call", {
      name: "odoo_permission_profiles",
      arguments: {},
    });
    const permissionProfilesBody = parseToolCallText(permissionProfiles);
    ok(
      "odoo_permission_profiles round-trips to a real ok:true response",
      permissionProfilesBody?.ok === true &&
        typeof permissionProfilesBody?.active_profile?.name === "string",
      JSON.stringify(permissionProfilesBody)
    );

    // odoo_risk_classification argument-shaping: `args` (the whole arguments
    // object, including `operations`) is forwarded verbatim to callOdoo() —
    // a destructive write on a financial model must classify as high risk,
    // financial=true, destructive=true, proving `operations` actually
    // reached classify_operations_risk() rather than being dropped.
    const riskClassification = await client.request("tools/call", {
      name: "odoo_risk_classification",
      arguments: { operations: [{ operation: "unlink", model: "account.move" }] },
    });
    const riskClassificationBody = parseToolCallText(riskClassification);
    ok(
      "odoo_risk_classification forwards operations -> high/financial/destructive",
      riskClassificationBody?.ok === true &&
        riskClassificationBody?.classification?.risk === "high" &&
        riskClassificationBody?.classification?.financial === true &&
        riskClassificationBody?.classification?.destructive === true,
      JSON.stringify(riskClassificationBody)
    );

    // 16d. AH-0219's own follow-up named 4 remaining zero-MCP-coverage tools
    // after closing odoo_permission_profiles/odoo_risk_classification:
    // odoo_action_plan, odoo_execute_plan, odoo_multi_company_readiness,
    // odoo_okf_bundle. odoo_multi_company_readiness is the safest of the
    // four to close next — argument-free (inputSchema has no properties),
    // read-only diagnostic, no company scoping/cursor branching and no
    // write path, same shape as odoo_permission_profiles above. Assert on a
    // real field beyond ok:true to prove the response actually reached the
    // Python handler and was not just an empty envelope.
    const multiCompanyReadiness = await client.request("tools/call", {
      name: "odoo_multi_company_readiness",
      arguments: {},
    });
    const multiCompanyReadinessBody = parseToolCallText(multiCompanyReadiness);
    ok(
      "odoo_multi_company_readiness round-trips to a real ok:true response",
      multiCompanyReadinessBody?.ok === true &&
        typeof multiCompanyReadinessBody?.companies?.count === "number" &&
        Array.isArray(multiCompanyReadinessBody?.gaps),
      JSON.stringify(multiCompanyReadinessBody)
    );

    // 16e. AH-0222 closes odoo_action_plan, the next-safest of the 3
    // remaining zero-MCP-coverage tools AH-0221 named (odoo_action_plan,
    // odoo_execute_plan, odoo_okf_bundle). odoo_action_plan is read-only
    // (`executes: false` always) and forwards `args` verbatim to
    // /agentic/v1/action_plan, with only `goal` required. Assert on
    // real plan fields (echoed goal, resolved intent/title, risk
    // classification) rather than just ok:true, to prove the dispatch
    // reached select_action_plan_template()/classify_operations_risk()
    // rather than returning an empty envelope.
    const actionPlan = await client.request("tools/call", {
      name: "odoo_action_plan",
      arguments: { goal: "Follow up on overdue invoices" },
    });
    const actionPlanBody = parseToolCallText(actionPlan);
    ok(
      "odoo_action_plan forwards goal -> resolved plan with risk classification",
      actionPlanBody?.ok === true &&
        actionPlanBody?.executes === false &&
        actionPlanBody?.goal === "Follow up on overdue invoices" &&
        typeof actionPlanBody?.plan?.intent === "string" &&
        typeof actionPlanBody?.plan?.title === "string" &&
        typeof actionPlanBody?.plan?.risk_classification?.risk === "string",
      JSON.stringify(actionPlanBody)
    );

    // 16f. AH-0224 closes odoo_okf_bundle, the next-safest of the 2
    // remaining zero-MCP-coverage tools AH-0222 named (odoo_execute_plan,
    // odoo_okf_bundle). odoo_okf_bundle is argument-free (inputSchema has
    // no properties) and read-only — it never creates/writes/calls
    // anything, only reads the current ERP state and renders it as OKF
    // markdown files — same shape as odoo_multi_company_readiness /
    // odoo_permission_profiles above. Assert on real bundle fields
    // (okf_version, a positive file_count, a files array whose entries
    // look like real OKF documents) to prove the dispatch reached
    // build_okf_bundle() rather than returning an empty envelope.
    const okfBundle = await client.request("tools/call", {
      name: "odoo_okf_bundle",
      arguments: {},
    });
    const okfBundleBody = parseToolCallText(okfBundle);
    ok(
      "odoo_okf_bundle round-trips to a real ok:true response with files",
      okfBundleBody?.ok === true &&
        okfBundleBody?.okf_version === "0.1" &&
        typeof okfBundleBody?.file_count === "number" &&
        okfBundleBody?.file_count > 0 &&
        Array.isArray(okfBundleBody?.files) &&
        okfBundleBody?.files.length === okfBundleBody?.file_count &&
        typeof okfBundleBody?.files[0]?.path === "string" &&
        typeof okfBundleBody?.files[0]?.content === "string",
      JSON.stringify({
        ok: okfBundleBody?.ok,
        okf_version: okfBundleBody?.okf_version,
        file_count: okfBundleBody?.file_count,
        first_file_path: okfBundleBody?.files?.[0]?.path,
      })
    );

    // 16g. AH-0225 closes odoo_execute_plan, the last zero-MCP-coverage tool
    // named by the AH-0219/AH-0221/AH-0222/AH-0224 sweep. Unlike the other
    // closures above, odoo_execute_plan can perform real writes when called
    // with an already-approved AHR reference, so this test deliberately
    // exercises only the safe rejection path — approved omitted (required by
    // the tool's own inputSchema, so the dispatch never reaches Odoo with a
    // truthy approved) — and asserts on the controller's actual
    // "approval_required" error shape (ok:false, error.code/error.message),
    // never a live execution.
    const executePlanRejected = await client.request("tools/call", {
      name: "odoo_execute_plan",
      arguments: {
        plan: { operations: [{ operation: "search_read", model: "res.partner", domain: [] }] },
        approved: false,
      },
    });
    const executePlanRejectedBody = parseToolCallText(executePlanRejected);
    ok(
      "odoo_execute_plan without approved=true is rejected, not executed",
      executePlanRejectedBody?.ok === false &&
        executePlanRejectedBody?.error?.code === "approval_required",
      JSON.stringify(executePlanRejectedBody)
    );

    // 17. malformed JSON-RPC line -> JSON-RPC parse error (-32700), id null
    const rawLines = await client.sendRawAndWait("{not json");
    const parseErr = rawLines.map((l) => {
      try {
        return JSON.parse(l);
      } catch {
        return null;
      }
    }).find((m) => m && m.error);
    ok(
      "malformed JSON-RPC line gets a -32700 parse error",
      parseErr?.error?.code === -32700 && parseErr?.id === null,
      JSON.stringify(parseErr)
    );

    // 18. unknown method -> -32601 method not found
    const unknownMethod = await client.request("totally/bogus", {});
    ok(
      "unknown method gets a -32601 error",
      unknownMethod.error?.code === -32601,
      JSON.stringify(unknownMethod)
    );
  } finally {
    client.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed > 0 ? 1 : 0);
}

main().catch((err) => {
  console.error("test-mcp-server.mjs crashed:", err);
  process.exit(1);
});
