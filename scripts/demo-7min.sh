#!/usr/bin/env bash
# demo-7min.sh — "Replace SAP Workflow from Claude in 7 Minutes"
# Runs all 7 demo steps against a local Odoo instance seeded with seed-demo-screencast.
#
# Usage:
#   scripts/demo-7min.sh [--base URL] [--key TOKEN] [--step N]
#
# Defaults: BASE=http://localhost:8069  KEY=dev-agentic-key  STEP=all

set -euo pipefail

BASE="${AGENTIC_BASE:-http://localhost:8069}"
KEY="${AGENTIC_KEY:-dev-agentic-key}"
STEP="${1:-all}"
ONLY_STEP=""

# Parse flags
while [[ $# -gt 0 ]]; do
  case "$1" in
    --base) BASE="$2"; shift 2 ;;
    --key)  KEY="$2";  shift 2 ;;
    --step) ONLY_STEP="$2"; shift 2 ;;
    *) shift ;;
  esac
done

AH() { printf '\n\033[1;36m── %s\033[0m\n' "$*"; }
OK() { printf '\033[0;32m✓ %s\033[0m\n' "$*"; }
NOTE() { printf '\033[0;33m  %s\033[0m\n' "$*"; }
PAUSE() { read -rp $'\033[0;35m  [Enter to continue...]\033[0m ' _; }

run_step() {
  [[ -z "$ONLY_STEP" || "$ONLY_STEP" == "$1" ]]
}

# ── Health check ──────────────────────────────────────────────────────────────
AH "Health check"
HEALTH=$(curl -sf "$BASE/agentic/v1/health" -H "authorization: Bearer $KEY" || true)
if [[ -z "$HEALTH" ]] || echo "$HEALTH" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('ok') else 1)" 2>/dev/null; then
  OK "Odoo is up"
else
  echo "$HEALTH"
  echo ""
  NOTE "Odoo may not be running. Start with:"
  NOTE "  DOCKER_API_VERSION=1.44 /opt/homebrew/bin/docker compose up -d"
  NOTE "  scripts/seed-demo-screencast"
  exit 1
fi

# ── Step 1: Business Snapshot ─────────────────────────────────────────────────
if run_step 1; then
  AH "Minute 1 — Business Snapshot"
  NOTE "Agent reads current business state — zero risk, no approval needed."
  echo ""
  curl -s "$BASE/agentic/v1/business_snapshot" \
    -H "authorization: Bearer $KEY" \
    -H "content-type: application/json" \
    -d '{"sample_limit": 3}' | python3 -m json.tool
  OK "Snapshot retrieved"
  PAUSE
fi

# ── Step 2: Business Events ───────────────────────────────────────────────────
if run_step 2; then
  AH "Minute 2 — Business Events (last 48 h)"
  NOTE "Agent scans CRM, Sales, Inventory, Accounting, Projects for recent changes."
  echo ""
  curl -s "$BASE/agentic/v1/business_events" \
    -H "authorization: Bearer $KEY" \
    -H "content-type: application/json" \
    -d '{"window_hours": 48}' | python3 -m json.tool
  OK "Events retrieved — look for delivery-risk signals in Inventory"
  PAUSE
fi

# ── Step 3: Action Plan ───────────────────────────────────────────────────────
if run_step 3; then
  AH "Minute 3 — Action Plan"
  NOTE "Agent proposes typed, non-executing operations in response to a natural-language goal."
  NOTE "Notice: risk=medium, requires_approval=true — agent is blocked."
  echo ""
  curl -s "$BASE/agentic/v1/action_plan" \
    -H "authorization: Bearer $KEY" \
    -H "content-type: application/json" \
    -d '{
      "goal": "Escalate the Glob.ai renewal opportunity to high priority due to delivery risk and notify the account manager",
      "context": {"domain": "crm", "urgency": "high"}
    }' | python3 -m json.tool
  OK "Plan generated — cannot execute without durable approval reference"
  PAUSE
fi

# ── Step 4: Approval Request ──────────────────────────────────────────────────
AHR=""
if run_step 4; then
  AH "Minute 4 — Approval Request"
  NOTE "Agent creates a durable work item in Odoo. Operator receives typed plan, not a chat message."
  echo ""
  APPROVAL_RESP=$(curl -s -X POST "$BASE/agentic/v1/approval_requests" \
    -H "authorization: Bearer $KEY" \
    -H "content-type: application/json" \
    -d '{
      "goal": "Escalate Glob.ai Renewal to high priority — delivery risk detected",
      "requested_by": "claude/demo-session",
      "risk": "medium",
      "plan": {
        "title": "Escalate Glob.ai CRM opportunity",
        "operations": [
          {
            "operation": "write",
            "purpose": "Set opportunity to urgent after delivery risk detected",
            "payload": {
              "model": "crm.lead",
              "ids": [1],
              "values": {"priority": "3", "probability": 88}
            }
          }
        ]
      }
    }')
  echo "$APPROVAL_RESP" | python3 -m json.tool
  AHR=$(echo "$APPROVAL_RESP" | python3 -c "import sys,json; print(json.load(sys.stdin).get('approval_reference',''))" 2>/dev/null || true)
  if [[ -n "$AHR" ]]; then
    OK "Approval request created: $AHR"
    export DEMO_AHR="$AHR"
    echo "$AHR" > /tmp/demo-agentic-ahr.txt
  else
    NOTE "Could not extract approval reference — check response above"
  fi
  PAUSE
fi

# Load AHR if skipping step 4
if [[ -z "$AHR" && -f /tmp/demo-agentic-ahr.txt ]]; then
  AHR=$(cat /tmp/demo-agentic-ahr.txt)
fi

# ── Step 5: Operator Approves ─────────────────────────────────────────────────
APPROVAL_ID=""
if run_step 5; then
  AH "Minute 5 — Operator Approves"
  NOTE "Option A: Open http://localhost:8069/agentic/ui/approvals on mobile and tap Approve."
  NOTE "Option B: Approve via API (shown below)."
  echo ""

  # List pending approvals
  PENDING=$(curl -s "$BASE/agentic/v1/approval_requests?status=pending" \
    -H "authorization: Bearer $KEY")
  echo "$PENDING" | python3 -m json.tool

  APPROVAL_ID=$(echo "$PENDING" | python3 -c "
import sys, json
d = json.load(sys.stdin)
reqs = d.get('requests', [])
print(reqs[0]['id'] if reqs else '')
" 2>/dev/null || true)

  if [[ -n "$APPROVAL_ID" ]]; then
    echo ""
    NOTE "Approving request id=$APPROVAL_ID via API..."
    curl -s -X POST "$BASE/agentic/v1/approval_requests/$APPROVAL_ID/approve" \
      -H "authorization: Bearer $KEY" \
      -H "content-type: application/json" \
      -d '{"note": "Confirmed delivery risk. Escalate to high priority."}' | python3 -m json.tool
    OK "Approved — status is now 'approved'"
  else
    NOTE "No pending approval found — may already be approved or AHR from a previous run."
    NOTE "Approve manually at http://localhost:8069/agentic/ui/approvals"
  fi
  PAUSE
fi

# ── Step 6: Execute Approved Plan ─────────────────────────────────────────────
if run_step 6; then
  AH "Minute 6 — Execute Approved Plan"
  NOTE "Agent presents AHR token. Odoo validates, executes in savepoint, returns rollback data."
  echo ""

  if [[ -z "$AHR" ]]; then
    echo "  No AHR token found. Run step 4 first or set DEMO_AHR env var."
    exit 1
  fi

  NOTE "Using approval reference: $AHR"
  echo ""
  curl -s -X POST "$BASE/agentic/v1/execute_plan" \
    -H "authorization: Bearer $KEY" \
    -H "content-type: application/json" \
    -d "{
      \"approved\": true,
      \"approval_reference\": \"$AHR\",
      \"plan\": {
        \"operations\": [
          {
            \"operation\": \"write\",
            \"purpose\": \"Escalate opportunity to urgent after operator approval\",
            \"payload\": {
              \"model\": \"crm.lead\",
              \"ids\": [1],
              \"values\": {\"priority\": \"3\", \"probability\": 88}
            }
          }
        ]
      }
    }" | python3 -m json.tool
  OK "Executed — check previous_values for rollback plan and audit_log_id"
  PAUSE
fi

# ── Step 7: Audit Trail ────────────────────────────────────────────────────────
if run_step 7; then
  AH "Minute 7 — Audit Trail"
  NOTE "Every agent call is logged — reads, plans, approvals, writes. Queryable and retention-aware."
  echo ""
  curl -s "$BASE/agentic/v1/audit_logs?limit=5" \
    -H "authorization: Bearer $KEY" | python3 -m json.tool
  echo ""
  OK "Done. Open Odoo backend to see Agentic ERP → Audit Logs and Approvals."
  NOTE "  http://localhost:8069/web"
  NOTE "  Login: admin / admin"
fi

echo ""
printf '\033[1;32m══ Demo complete ══\033[0m\n'
echo ""
echo "Reset state:  scripts/seed-demo-screencast && docker compose restart odoo"
echo "Full script:  docs/DEMO_SCRIPT.md"
