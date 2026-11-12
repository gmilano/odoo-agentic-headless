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
// (BACKLOG.md daily notes 2026-10-18/19).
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

    // 15. malformed JSON-RPC line -> JSON-RPC parse error (-32700), id null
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

    // 16. unknown method -> -32601 method not found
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
