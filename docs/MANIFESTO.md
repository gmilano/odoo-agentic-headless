# The Next ERP Has No Screens First

*A manifesto for agent-native enterprise software.*

---

## The Screen Was Never the Point

ERP software was born as a database of record with a skin of forms on top.
Every screen — the purchase order, the approval workflow, the inventory valuation
report — is a carefully negotiated interface between a human and data that the
human wasn't meant to touch directly.

The screen was a compromise. It said: *the system is complex, the data is
dangerous, so here is a narrow path through it designed for one job, one role,
one task at a time.*

That compromise made sense in 1990. It made less sense in 2010. By 2025 it was
actively preventing businesses from operating at the speed that agents unlock.

The next ERP has no screens first. It has a comprehension layer first.

---

## What Changed

The bottleneck was never the database. ERP databases are fast.

The bottleneck was the translation layer between what a business needs to know or
do and what a human can navigate through a hierarchical menu system designed for
a specific business process that may or may not match how this company actually
works.

Language models dissolved that bottleneck.

An agent can read a business snapshot, understand pipeline risk, draft a
corrective action, submit it for approval, and execute the approved plan —
without a single click. Not because it skips the controls. Because the controls
were rebuilt around intent, not screens.

This is not a chatbot over ERP. A chatbot over ERP is a search bar with
conversational sugar. The user still navigates to the answer; the chat just makes
it slightly faster.

An agent-native ERP changes the abstraction entirely:

- The agent **understands** what the business is — not just which tables exist.
- The agent **plans** what to do before touching anything.
- The plan is **reviewable** before it executes.
- Execution is **atomic, audited, and reversible** by design.
- Operators **approve intent**, not forms.

---

## The Comprehension Contract

The central primitive of an agent-native ERP is not a CRUD API.
It is a **comprehension contract**.

A comprehension contract says:

> Here is what this business is right now.
> Here is what changed since you last looked.
> Here is what is at risk.
> Here is what the agent proposes to do about it.
> Here is what will happen if it does.
> You decide.

Every endpoint in this system is designed around that contract:

| Layer | Endpoint | What the agent gets |
|---|---|---|
| Understand | `business_snapshot` | Counts, trends, risk signals across the full ERP |
| Understand | `business_events` | Normalized changes: what moved, who touched it |
| Understand | `business_cockpit` | Executive view: revenue, pipeline, cash, inventory, delivery risk |
| Plan | `action_plan` | Typed, reviewable operations — never executes |
| Approve | `approval_requests` | Durable, Odoo-resident approval queue |
| Operate | `execute_plan` | Executes *only* approved, referenced plans |
| Audit | `audit_logs` | Every API call, result, and rollback hint |
| Export | `okf_bundle` | The business as a structured knowledge graph |

The agent can read and plan freely. It cannot write without a human or a policy
saying so.

---

## Safety Is Not a Feature. It Is the Architecture.

Traditional ERP security is authorization: can this user perform this operation?

Agent-native ERP safety is comprehension: does the system understand what this
operation means before it happens?

The difference matters when the operator is not a human sitting at a desk
reviewing a form. The operator may be an agent in a loop, receiving a business
snapshot at 03:00, identifying a risk, generating a corrective action, and
submitting it for the 08:00 human review window.

The safety properties that matter for agents are different from those that matter
for humans:

**For humans:** authentication, role-based access control, audit trail.

**For agents:** risk classification before planning, no-execution planning
surface, durable approval references, savepoint-based execution, rollback
hints on every write, audit trail linked to approval record.

These are not add-ons. They are the primitive layer. Without them, an agent
operating an ERP is a script with good marketing.

---

## The Approval Queue Is the New Inbox

Every knowledge worker has an inbox. It is the place where decisions they need to
make accumulate.

In agent-native ERP, the approval queue is the inbox. It accumulates not emails
or tasks but **typed, reviewable, executable business operations** that the agent
has planned and the business needs a human to authorize.

This changes what "approval" means. It is no longer a form signature. It is a
semantic act: *I have read what this agent proposes, I understand the risk
classification, I approve the execution of this specific plan, and I know that
the system will record this and can reverse it if needed.*

An operator who approves via the mobile UI at 07:55 is exercising genuine
judgment. The plan is already typed, risk-scored, and linked to the business
event that generated it. The approval takes sixty seconds. The execution takes
another ten. The audit log is permanent.

That is faster, safer, and more auditable than the equivalent SAP workflow.

---

## Why Odoo

Odoo was not built for agents. It was built for humans, as most ERP software is.

But Odoo has three properties that make it the right substrate for this
experiment:

**1. A complete, coherent data model.**
CRM, Sales, Purchase, Inventory, Accounting, Projects, HR — all in one schema,
all relationally linked. An agent that understands one Odoo company understands
what the business is doing across every function.

**2. Python all the way down.**
The Odoo ORM, business logic, and workflow are Python. A headless API layer
written in Python can reach everything — models, methods, audit hooks — without
a translation layer.

**3. An open-source core.**
The agentic layer is not a vendor feature. It is a module. It can be audited,
forked, replaced. The business owns the data, the code, and the agent contract.

This is not a commitment to Odoo forever. It is a statement that the
comprehension contract can be built on any sufficiently expressive ERP substrate.
Odoo is where we proved it.

---

## What This Is Not

**Not a low-code workflow builder.** There are no triggers, no drag-and-drop
action sequences, no if-this-then-that. The agent reads, reasons, and plans.
The human approves. The system executes.

**Not an RPA wrapper.** RPA automates the screen. This eliminates the screen
from the execution path. The agent talks to the data, not the interface.

**Not a chatbot layer.** Conversational access to ERP data is a feature. It is
not the architecture. The architecture is the comprehension contract: typed,
auditable, reversible operations backed by a durable approval queue.

**Not a replacement for Odoo's UI.** Humans will still use Odoo's screens for
configuration, exception handling, and situations where visual exploration is
the right tool. The agentic layer handles the operational volume — the
repetitive, time-sensitive, cross-functional work that agents can do faster and
safer than a human clicking through a menu tree.

---

## The Business Case in One Paragraph

Every mid-market company running SAP or a comparably complex ERP spends a
meaningful fraction of its operating budget on people whose job is to navigate
the ERP — enter data, run reports, approve requests, escalate exceptions. That
work is not the business. It is overhead on the business. An agent-native ERP
does not eliminate those people; it redirects them from data entry and navigation
to judgment and oversight. The approval queue is not empty — it is populated with
decisions that actually require human judgment, instead of decisions that require
human navigation.

---

## What We Built

`odoo-agentic-headless` is a proof of this contract running on Odoo 19.0.

It has:

- Eleven typed API endpoints for comprehension, planning, approval, execution,
  and audit.
- A risk classifier that scores every operation before it executes.
- A durable approval queue inside Odoo with a mobile operator UI.
- Savepoint-based execution with concrete rollback hints on every write.
- A 90-day audit log linked from every approval and execution.
- Permission profiles for four operator roles (executive, ops, finance, admin).
- An MCP server that exposes all endpoints as typed tools for Claude and
  Wany agents.
- An OKF bundle export that makes the business readable as a structured knowledge
  graph.

It does not have a UI for most of this. The UI is the agent. The operator
interface is the approval queue. The executive interface is the business cockpit.

---

## The Next Step

The next ERP is not built on screens. It is built on three things:

**A comprehension layer** that tells any agent what the business is, what
changed, and what is at risk — at any moment, in machine-readable form.

**A planning surface** that lets agents propose typed, reviewable, risk-scored
operations without executing them.

**An approval and execution contract** that ensures every write is human-
authorized, atomically executed, audited, and reversible.

Everything else — the screens, the menus, the forms — is optional. Some humans
will want them. Most agents will not.

The companies that adopt this model first will not just operate faster. They will
operate with a different relationship to their data: one where the ERP is not a
system you navigate but a system that understands your business and acts on it,
safely, with your permission, on record.

That is the next ERP.

---

*Built in Montevideo. Running on Odoo 19.0. Open source under LGPL-3.0.*

*`github.com/gmilano/odoo-agentic-headless`*
