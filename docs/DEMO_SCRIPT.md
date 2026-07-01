# Replace SAP Workflow from Claude in 7 Minutes

## Premise

A key supplier is late. The delivery delay threatens a €185 000 renewal with your top
customer. In a traditional ERP, fixing this takes four screens, three departments, and
fifteen minutes of navigation. Here it takes one sentence to an agent and one tap by an
operator.

This demo runs against a local Odoo 19.0 instance seeded with `scripts/seed-demo-company`.

---

## Prerequisites

```bash
cd ~/Projects/odoo-agentic-headless
DOCKER_API_VERSION=1.44 /opt/homebrew/bin/docker compose up -d
scripts/seed-demo-company
DOCKER_API_VERSION=1.44 /opt/homebrew/bin/docker compose restart odoo
export AGENTIC_KEY=dev-agentic-key
export BASE=http://localhost:8069
```

Confirm system is up:

```bash
curl -s $BASE/agentic/v1/health | python3 -m json.tool
```

Expected: `{"ok": true, ...}`

---

## Minute 1 — Business Snapshot: What Is This Company Doing Right Now?

**Narrator:** The agent starts every session with a business snapshot. No screens, no dashboards — just typed context.

```bash
curl -s $BASE/agentic/v1/business_snapshot \
  -H "authorization: Bearer $AGENTIC_KEY" \
  -H "content-type: application/json" \
  -d '{"sample_limit": 3}' | python3 -m json.tool
```

**Point out:**
- `summary` block: company name, domain coverage, record counts
- `trend_memory`: change since the last snapshot (delta-aware)
- `risk` field: `low` — comprehension is always safe, no approval needed

**Talk track:** "In SAP you'd open five transactions to get this picture. Here the agent reads
it in one call. Risk is low because nothing changes — the agent is just learning the company."

---

## Minute 2 — Business Events: What Just Changed?

**Narrator:** The agent scans for recent activity across CRM, Sales, Inventory, Accounting, and Projects.

```bash
curl -s $BASE/agentic/v1/business_events \
  -H "authorization: Bearer $AGENTIC_KEY" \
  -H "content-type: application/json" \
  -d '{"window_hours": 48}' | python3 -m json.tool
```

**Point out:**
- `events` array: typed records, domain, actor, timestamp
- `signals` block: what the system thinks is worth attention
- `quiet_domains`: domains with zero recent activity (also a signal)

**Talk track:** "The agent sees a delivery-risk signal in Inventory. In traditional ERP, nobody
would know until the customer called. The agent surfaces it proactively."

---

## Minute 3 — Action Plan: What Should We Do?

**Narrator:** The agent proposes a typed, non-executing plan in response to a natural-language goal.

```bash
curl -s $BASE/agentic/v1/action_plan \
  -H "authorization: Bearer $AGENTIC_KEY" \
  -H "content-type: application/json" \
  -d '{
    "goal": "Escalate the Glob.ai renewal opportunity to high priority due to delivery risk and notify the account manager",
    "context": {"domain": "crm", "urgency": "high"}
  }' | python3 -m json.tool
```

**Point out:**
- `plan.operations`: typed steps — no vague text, actual Odoo field writes
- `risk_classification`: `risk: medium`, `requires_approval: true`
- `requires_durable_approval_reference: true` — the agent cannot self-approve

**Talk track:** "This is not 'the AI did something'. The plan is typed, inspectable, and blocked.
It cannot execute without a human approval reference. This is the safety contract."

---

## Minute 4 — Approval Request: The Operator's Inbox

**Narrator:** The agent creates an approval request inside Odoo. The operator gets it as a typed work item, not a chat message.

```bash
curl -s -X POST $BASE/agentic/v1/approval_requests \
  -H "authorization: Bearer $AGENTIC_KEY" \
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
          "purpose": "Set opportunity priority to urgent after delivery risk detected in inventory",
          "payload": {
            "model": "crm.lead",
            "ids": [1],
            "values": {"priority": "3", "probability": 88}
          }
        }
      ]
    }
  }' | python3 -m json.tool
```

**Point out:**
- `approval_reference`: the `AHR-...` token that unlocks execution
- `status: pending` — execution is blocked until this changes
- Save the `approval_reference` value for Minute 6

```bash
# Save it:
AHR=$(curl -s -X POST $BASE/agentic/v1/approval_requests \
  -H "authorization: Bearer $AGENTIC_KEY" \
  -H "content-type: application/json" \
  -d '{
    "goal": "Escalate Glob.ai Renewal to high priority — delivery risk detected",
    "requested_by": "claude/demo-session",
    "risk": "medium",
    "plan": {"title": "Escalate Glob.ai CRM opportunity","operations":[{"operation":"write","purpose":"Escalate","payload":{"model":"crm.lead","ids":[1],"values":{"priority":"3","probability":88}}}]}
  }' | python3 -c "import sys,json; print(json.load(sys.stdin)['approval_reference'])")
echo "Approval token: $AHR"
```

**Talk track:** "The approval request is a first-class Odoo record — not a Slack message, not a
comment. It has a state machine, an audit trail, and a typed plan attached."

---

## Minute 5 — Operator Approves (30 seconds)

**Narrator:** The operator opens the mobile approval UI — no VPN, no ERP client.

1. Open **http://localhost:8069/agentic/ui/approvals** on mobile (or desktop).
2. Find the pending request.
3. Tap **Approve**.

Or approve via API (for the CLI demo path):

```bash
# List pending approvals to get the numeric ID:
curl -s "$BASE/agentic/v1/approval_requests?status=pending" \
  -H "authorization: Bearer $AGENTIC_KEY" | python3 -m json.tool

# Approve by ID (replace 1 with actual id from above):
curl -s -X POST "$BASE/agentic/v1/approval_requests/1/approve" \
  -H "authorization: Bearer $AGENTIC_KEY" \
  -H "content-type: application/json" \
  -d '{"note": "Confirmed delivery risk. Escalate to high priority."}' | python3 -m json.tool
```

**Talk track:** "This is the human-in-the-loop moment. The operator reads the typed plan,
understands the reason, and approves. It takes 10 seconds. In SAP this is a three-form workflow
that takes a day."

---

## Minute 6 — Execute the Approved Plan

**Narrator:** The agent presents the `AHR-...` token alongside the plan. Odoo validates it, executes within a savepoint, and returns rollback data.

```bash
curl -s -X POST $BASE/agentic/v1/execute_plan \
  -H "authorization: Bearer $AGENTIC_KEY" \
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
```

**Point out:**
- `status: success`, `operations_executed: 1`
- `results[0].previous_values`: what the field was before — the rollback plan
- `audit_log_id`: the audit record created for this execution
- Approval token is now `consumed` — cannot be replayed

**Talk track:** "Every write returns the previous values. The agent can reverse this in one more
call. This is more auditable than any SAP change log, and the rollback is machine-executable."

---

## Minute 7 — Audit Trail

**Narrator:** Show what was logged — every call, every decision, every actor.

```bash
curl -s "$BASE/agentic/v1/audit_logs?limit=5" \
  -H "authorization: Bearer $AGENTIC_KEY" | python3 -m json.tool
```

**Point out:**
- `logs` array: endpoint, operation, status, risk classification, auth actor
- `retention_policy`: 90-day auto-purge with expiring-log count
- The business snapshot from Minute 1 is in here — every read is logged, not just writes

Then show the Odoo backend audit view:

**http://localhost:8069/web → Agentic ERP → Audit Logs**
**http://localhost:8069/web → Agentic ERP → Approvals** (status: consumed)

**Talk track:** "Every agent action is on the record. Not in a separate analytics tool — inside
Odoo itself, as a first-class model with retention policy. Compliance teams can query this the
same day."

---

## Summary

| Step | What happened | Time |
|------|--------------|------|
| Snapshot | Agent reads current business state | 0:30 |
| Events | Agent detects delivery risk signal | 0:45 |
| Action plan | Agent proposes typed, risk-scored operations | 0:45 |
| Approval request | Agent creates durable work item in Odoo | 0:30 |
| Operator approves | Human reviews typed plan, taps Approve | 0:20 |
| Execute | Agent executes inside savepoint, returns rollback | 0:30 |
| Audit | Every call and write on the record | 0:30 |
| **Total** | | **~4:00** |

The demo runs in 4 minutes because we skip the SAP part. The full 7-minute story includes the
counter-demo: try to do the same escalation in a traditional ERP, and count the clicks.

---

## What This Is Not

- Not a chatbot over ERP. Natural language is the input; the ERP model is the output.
- Not unilateral AI action. Every medium/high risk write is gated by a durable human approval.
- Not a new database. Odoo is the system of record. The agent layer is additive.

---

## Reset Demo State

```bash
# Remove demo approvals and re-seed:
scripts/seed-demo-company
DOCKER_API_VERSION=1.44 /opt/homebrew/bin/docker compose restart odoo
```
