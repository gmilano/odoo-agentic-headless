<div align="center">

# 🧠 Odoo Agentic Headless

**A headless, agent-friendly control plane for Odoo — with real human-in-the-loop governance.**

Let AI agents *inspect*, *understand*, *plan* and *safely operate* on Odoo —
without ever touching the web UI, and without ever writing to production
unsupervised.

[![Odoo](https://img.shields.io/badge/Odoo-19.0-714B67?logo=odoo&logoColor=white)](https://www.odoo.com/)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![API](https://img.shields.io/badge/API-v1-00B894)](#-agentic-api)
[![MCP](https://img.shields.io/badge/MCP-29%20tools-6C5CE7)](#-mcp-server)
[![Tests](https://img.shields.io/badge/tests-380%20passing-2ECC71)](#)
[![License](https://img.shields.io/badge/License-LGPL--3.0-blue.svg)](LICENSE)

</div>

---

## ✨ What is this?

This workspace keeps **upstream Odoo** in `vendor/odoo` and your **custom modules**
in `custom_addons`. The flagship module is **`agentic_headless`** — a
guard-railed JSON API, with a 29-tool MCP server on top, that gives agents
everything they need to work with Odoo programmatically.

Dozens of projects now connect an LLM to Odoo's XML-RPC/MCP layer. What's rare
— and what this project is built around — is a **real approval workflow**:
a durable, multi-user queue that a human can review and approve *from a
different device, asynchronously*, with every operation pre-classified by
risk. Most alternatives either execute directly under the calling user's
normal Odoo permissions, or gate writes behind a same-session confirmation
token. Neither is a human-in-the-loop control — this is.

| 🎯 Capability | What it gives an agent |
|---|---|
| 🔍 **Inspect** | Schemas, records, installed modules & capabilities |
| 📊 **Understand** | Business snapshots, normalized events, executive cockpit, entity timelines, record watchlists, snapshot diffs |
| 🧭 **Plan** | Safe action plans that never execute on their own, with automatic module-gap detection |
| ✅ **Approve** | A **durable, multi-user approval queue** + a mobile approval UI — reviewed asynchronously, not in the agent's session |
| 🚦 **Classify risk** | Every write/call operation is tiered 🟢 low / 🟡 medium / 🔴 high *before* it reaches a human reviewer |
| ⚙️ **Operate** | Create / write / call — gated behind auth, risk tiers, approval & audit logs, with rollback hints |
| 📚 **Export** | Open Knowledge Format (OKF) bundles for an agent-readable wiki |
| 🧩 **Onboard** | Maps a plain-text business need to the right Odoo modules + install order (`saas_onboarding`) |

---

## 🗂️ Layout

```text
vendor/odoo/                          Upstream Odoo 19.0 shallow clone
custom_addons/agentic_headless/       The agentic JSON API module
config/odoo.conf.example              Local config template
scripts/dev-odoo                      Local source runner
scripts/dev-compose                   Docker runner
scripts/seed-demo-company             Full demo company seeder
docs/                                 DEMO.md · DAILY_LOOP.md
BACKLOG.md                            Working product backlog
```

---

## 🚀 First Run

### ⚡ Fast path — Docker

```bash
cd ~/Projects/odoo-agentic-headless
scripts/dev-compose up
```

Smoke test it:

```bash
curl -s http://localhost:8069/agentic/v1/health

curl -s http://localhost:8069/agentic/v1/search_read \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"model":"res.partner","domain":[],"fields":["name","email"],"limit":5}'
```

### 🛠️ Source path — deeper Odoo development

Install Odoo's macOS system dependencies first. PostgreSQL must be running and a
database user must exist.

```bash
cd ~/Projects/odoo-agentic-headless
$(brew --prefix python@3.12)/bin/python3.12 -m venv .venv
. .venv/bin/activate
pip install -r vendor/odoo/requirements.txt
cp config/odoo.conf.example config/odoo.conf
scripts/dev-odoo --init agentic_headless --database odoo_agentic
```

---

## 🔌 Agentic API

> 🔐 **Auth** — Set `AGENTIC_HEADLESS_API_KEY` before running Odoo.
> Every call must send: `Authorization: Bearer <key>`

Operations are tiered by risk. High-risk ones are gated behind explicit approval.

| Endpoint | Method | 🚦 Risk | Effect |
|---|---|:--:|---|
| `/agentic/v1/health` | `GET` | 🟢 | Liveness check |
| `/agentic/v1/capabilities` | `GET·POST` | 🟢 | Modules, models & guardrails self-description |
| `/agentic/v1/schema` | `POST` | 🟢 | Read model metadata |
| `/agentic/v1/search_read` | `POST` | 🟢 | Read records |
| `/agentic/v1/nl_search` | `POST` | 🟢 | Natural-language record search |
| `/agentic/v1/entity_summary` | `POST` | 🟢 | Single-record deep dive (9 entity types) |
| `/agentic/v1/batch_entity_summary` | `POST` | 🟢 | Up to 20 records in one call |
| `/agentic/v1/entity_timeline` | `POST` | 🟢 | Ordered change history for one record |
| `/agentic/v1/watchlist` | `POST` | 🟢 | Subscribe/poll for record changes |
| `/agentic/v1/business_snapshot` | `GET·POST` | 🟢 | Business comprehension summary |
| `/agentic/v1/business_events` | `GET·POST` | 🟢 | Normalized recent changes |
| `/agentic/v1/business_cockpit` | `GET·POST` | 🟢 | Executive metrics + insights |
| `/agentic/v1/diff_summary` | `POST` | 🟢 | Compare two historical snapshots |
| `/agentic/v1/agent_context` / `agent_digest` / `context_primer` | `GET·POST` | 🟢 | One-shot session primers for agent loops |
| `/agentic/v1/saas_onboarding` | `POST` | 🟢 | Map a business need to Odoo modules + install order |
| `/agentic/v1/okf_bundle` | `GET·POST` | 🟢 | Export OKF Markdown bundle |
| `/agentic/v1/audit_logs` / `audit_query` | `GET·POST` | 🟢 | Review / natural-language search the audit trail |
| `/agentic/v1/action_plan` | `POST` | 🟢 | Plan operations — **does not execute**, flags missing modules |
| `/agentic/v1/approval_requests` | `GET·POST` | 🟡 | Create / list durable, multi-user approvals |
| `/agentic/v1/create` | `POST` | 🟡 | Create a record |
| `/agentic/v1/write` | `POST` | 🟡 | Update records |
| `/agentic/v1/execute_plan` | `POST` | 🔴 | Execute an **approved** plan — with rollback hints |
| `/agentic/v1/call` | `POST` | 🔴 | Invoke a model method |

🛡️ **Guardrails:** Bearer-token auth scoped to a permission profile ·
private methods blocked · `search_read` capped at 200 · 90-day audit log ·
every medium/high-risk write requires an **approved approval-queue
reference** — the API rejects the write otherwise, it cannot be bypassed from
the agent's own session. Ask the API to describe itself anytime via
`/agentic/v1/capabilities`.

### 📱 Why the approval queue matters

Most "connect an AI agent to Odoo" projects (MCP servers, native Odoo AI
agents) execute under the calling user's standard Odoo permissions, or ask
the *same agent session* to confirm a write with a token. That means the only
thing stopping a bad write is the agent itself.

Here, a 🟡/🔴 write creates an `agentic.approval.request` record — a durable
row in the database, reviewable from the **mobile approval UI**
(`/agentic/ui/approvals`) by a human on a *different device*, at a *later
time*, who sees the risk tier and the plan before approving or rejecting.
`execute_plan` then requires that approval's reference; there is no code path
that lets an agent self-approve. That separation — not the JSON API itself —
is the part of this project that's hard to find elsewhere.

### 🤖 MCP server

`scripts/mcp-server.js` exposes 29 typed MCP tools covering the full API, so any
MCP-compatible agent (Claude, GEAI, Cursor…) gets the full capability set —
including `odoo_plan_and_submit`, which chains planning straight into the
approval queue in one call.

### 🧪 Examples

**Read records**

```bash
curl -s http://localhost:8069/agentic/v1/search_read \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"model":"res.partner","domain":[],"fields":["name","email"],"limit":5}'
```

**Business comprehension snapshot**

```bash
curl -s http://localhost:8069/agentic/v1/business_snapshot \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"sample_limit":3}'
```

**📈 Executive business cockpit** — revenue, pipeline, cash, inventory &
delivery risk, approvals, plus auto-generated insights.

```bash
curl -s http://localhost:8069/agentic/v1/business_cockpit \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"limit":20}'
```

**Recent normalized business events**

```bash
curl -s http://localhost:8069/agentic/v1/business_events \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"limit":10,"since_days":7}'
```

**Safe action planning (no execution)**

```bash
curl -s http://localhost:8069/agentic/v1/action_plan \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"goal":"Create a CRM lead for Acme with expected revenue 5000"}'
```

**📚 OKF knowledge bundle export**

```bash
curl -s http://localhost:8069/agentic/v1/okf_bundle \
  -H "authorization: Bearer dev-agentic-key" \
  -H "content-type: application/json" \
  -d '{"sample_limit":3}'
```

The response is an **Open Knowledge Format v0.1** bundle of Markdown file
entries. Agents can materialize the returned `files[].path` / `files[].content`
values into a directory, index them, or publish them as an agent-readable
business wiki.

---

## 🎬 Demo

Seed a full **CRM / Sales / Inventory / Accounting** demo company:

```bash
scripts/seed-demo-company
```

Then open the 📱 mobile approval UI:

```text
http://localhost:8069/agentic/ui/approvals
```

Log in with Odoo `admin` / `admin`. The full demo runbook lives in
[`docs/DEMO.md`](docs/DEMO.md).

---

## 🗺️ Roadmap & Rituals

- 📋 Working backlog → [`BACKLOG.md`](BACKLOG.md)
- 🔁 Daily implementation ritual → [`docs/DAILY_LOOP.md`](docs/DAILY_LOOP.md)

---

## 📄 License

Published under the **GNU Lesser General Public License v3.0** (`LGPL-3.0`),
matching the Odoo module manifest. See [`LICENSE`](LICENSE).
