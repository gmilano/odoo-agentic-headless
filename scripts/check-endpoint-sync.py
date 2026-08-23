#!/usr/bin/env python3
"""Regression check: ALLOWED_OPERATIONS and the MCP tool list must not drift silently.

Parses controllers/main.py's ALLOWED_OPERATIONS names and scripts/mcp-server.js's
tool names, then asserts every operation either has a matching MCP tool or is on
a documented, deliberate exception list (raw CRUD primitives with no MCP wrapper,
or a wrapper with an intentionally different name). Exits non-zero with a diff on
mismatch so drift is caught at commit time instead of discovered by hand later
(see BACKLOG.md AH-0137's MCP server version drift, and 2026-08-22's daily note
follow-up).

Usage: python3 scripts/check-endpoint-sync.py
"""
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTROLLER_FILE = REPO_ROOT / "custom_addons" / "agentic_headless" / "controllers" / "main.py"
MCP_SERVER_FILE = REPO_ROOT / "scripts" / "mcp-server.js"

# Operations deliberately exposed only via the raw HTTP API, not as MCP tools:
# low-level CRUD/schema primitives that agents are steered away from in favor
# of the higher-level comprehension/action endpoints.
OPS_WITHOUT_MCP_TOOL = {"call", "create", "schema", "search_read", "write"}

# operation name -> mcp tool name, when the MCP tool intentionally uses a
# different name than the underlying operation.
OP_TO_MCP_TOOL_OVERRIDE = {"events_stream": "events_poll"}

# MCP tools with no corresponding ALLOWED_OPERATIONS entry (meta tools, not
# business operations).
MCP_TOOLS_WITHOUT_OP = {"capabilities"}


def extract_operation_names(text):
    block_match = re.search(r"^ALLOWED_OPERATIONS = \[(.*?)^\]", text, re.S | re.M)
    if not block_match:
        raise SystemExit("could not locate ALLOWED_OPERATIONS block in controllers/main.py")
    return set(re.findall(r'"name":\s*"([a-zA-Z_]+)"', block_match.group(1)))


def extract_mcp_tool_names(text):
    return set(re.findall(r'name:\s*"odoo_([a-zA-Z_]+)"', text))


def main():
    op_names = extract_operation_names(CONTROLLER_FILE.read_text())
    mcp_names = extract_mcp_tool_names(MCP_SERVER_FILE.read_text())

    errors = []

    expected_mcp_for_ops = {
        OP_TO_MCP_TOOL_OVERRIDE.get(op, op) for op in op_names if op not in OPS_WITHOUT_MCP_TOOL
    }
    missing_mcp_tools = expected_mcp_for_ops - mcp_names
    if missing_mcp_tools:
        errors.append(
            "operations with no matching MCP tool (add one, or add to "
            f"OPS_WITHOUT_MCP_TOOL if intentional): {sorted(missing_mcp_tools)}"
        )

    stale_exceptions = OPS_WITHOUT_MCP_TOOL - op_names
    if stale_exceptions:
        errors.append(
            "OPS_WITHOUT_MCP_TOOL lists operations that no longer exist in "
            f"ALLOWED_OPERATIONS (stale exception, remove it): {sorted(stale_exceptions)}"
        )

    stale_overrides = set(OP_TO_MCP_TOOL_OVERRIDE) - op_names
    if stale_overrides:
        errors.append(
            "OP_TO_MCP_TOOL_OVERRIDE lists operations that no longer exist in "
            f"ALLOWED_OPERATIONS (stale override, remove it): {sorted(stale_overrides)}"
        )

    unexplained_mcp_tools = mcp_names - expected_mcp_for_ops - MCP_TOOLS_WITHOUT_OP
    if unexplained_mcp_tools:
        errors.append(
            "MCP tools with no matching ALLOWED_OPERATIONS entry (add the "
            "operation, or add to MCP_TOOLS_WITHOUT_OP if intentional): "
            f"{sorted(unexplained_mcp_tools)}"
        )

    stale_mcp_exceptions = MCP_TOOLS_WITHOUT_OP - mcp_names
    if stale_mcp_exceptions:
        errors.append(
            "MCP_TOOLS_WITHOUT_OP lists tools that no longer exist in "
            f"mcp-server.js (stale exception, remove it): {sorted(stale_mcp_exceptions)}"
        )

    if errors:
        print("endpoint/MCP tool sync check FAILED:")
        for e in errors:
            print(f"  - {e}")
        return 1

    print(
        f"endpoint/MCP tool sync check PASSED: {len(op_names)} operations, "
        f"{len(mcp_names)} MCP tools, {len(OPS_WITHOUT_MCP_TOOL)} documented exceptions."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
