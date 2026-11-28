import json
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class AgenticRequestLog(models.Model):
    _name = "agentic.request.log"
    _description = "Agentic Headless Request Log"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default="Agentic API request")
    endpoint = fields.Char(required=True, index=True)
    method = fields.Char(required=True)
    operation = fields.Char(index=True)
    model_name = fields.Char(index=True)
    status_code = fields.Integer(required=True, index=True)
    ok = fields.Boolean(index=True)
    error_code = fields.Char(index=True)
    authenticated = fields.Boolean(index=True)
    remote_addr = fields.Char()
    user_agent = fields.Char()
    payload_json = fields.Text()
    response_json = fields.Text()


class AgenticApprovalRequest(models.Model):
    _name = "agentic.approval.request"
    _description = "Agentic Headless Approval Request"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default="Agentic approval request")
    approval_reference = fields.Char(readonly=True, copy=False, index=True)
    status = fields.Selection(
        [
            ("pending", "Pending"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("consumed", "Consumed"),
            ("cancelled", "Cancelled"),
        ],
        required=True,
        default="pending",
        index=True,
    )
    risk = fields.Selection(
        [
            ("low", "Low"),
            ("medium", "Medium"),
            ("high", "High"),
        ],
        required=True,
        default="medium",
        index=True,
    )
    goal = fields.Char()
    requested_by = fields.Char()
    plan_json = fields.Text(required=True)
    normalized_operations_json = fields.Text(required=True)
    approval_note = fields.Text()
    rejection_reason = fields.Text()
    approved_by_id = fields.Many2one("res.users", readonly=True)
    approved_at = fields.Datetime(readonly=True)
    consumed_at = fields.Datetime(readonly=True)
    execution_result_json = fields.Text(readonly=True)
    scheduled_cron_id = fields.Many2one(
        "ir.cron",
        readonly=True,
        copy=False,
        help="Set when module_install schedules this approval's execution as a one-shot ir.cron job "
             "(async=true). Lets module_install_status report whether the cron ran, is retrying, or "
             "failed via ir.cron's own failure_count/first_failure_date bookkeeping.",
    )
    rollback_checklist_html = fields.Html(
        compute="_compute_rollback_checklist",
        string="Rollback Checklist",
        sanitize=False,
    )
    company_id = fields.Many2one(
        "res.company",
        readonly=True,
        copy=False,
        help="Best-effort company scope resolved at creation time from this request's "
             "normalized_operations_json ('write' operations targeting a company_id-carrying "
             "model, when every matching record resolves to the same single company). Left "
             "empty (shared/unresolved) when no write operation is checkable or when matching "
             "records span more than one company — callers must then fall back to the slower "
             "per-record inference the controller's company-scope filter already does. This is "
             "a stored fast path for that inference, not a replacement for create/search_read-only "
             "plans, which never carry an identifiable target company.",
    )

    @api.model
    def _infer_company_id_from_operations(self, normalized_operations_json):
        """Resolve a single company_id from this request's write operations, if unambiguous.

        Mirrors the controller's `_approval_request_in_company_scope` inference (only
        `write` operations touch an existing record id), but collects every company_id
        the referenced ids actually resolve to instead of just checking membership in one
        scope. Returns None when there is no checkable write operation, or when the
        referenced records resolve to more than one distinct company — both cases where a
        single stored company_id would be wrong rather than merely absent.
        """
        try:
            operations = json.loads(normalized_operations_json or "[]")
        except (ValueError, TypeError):
            return None
        if not isinstance(operations, list):
            return None

        found_company_ids = set()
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
            if not ids or model_name not in self.env:
                continue
            try:
                target_model = self.env[model_name].sudo()
                if "company_id" not in target_model.fields_get(attributes=["type"]):
                    continue
                records = target_model.browse(ids).exists()
                found_company_ids.update(records.mapped("company_id").ids)
            except Exception:
                return None

        if len(found_company_ids) == 1:
            return next(iter(found_company_ids))
        return None

    @api.depends("execution_result_json")
    def _compute_rollback_checklist(self):
        for record in self:
            record.rollback_checklist_html = _render_rollback_checklist(
                record.execution_result_json
            )

    def action_open_mobile_review(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_url",
            "url": f"/agentic/ui/approvals?approval_reference={self.approval_reference}",
            "target": "self",
        }

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for record in records:
            if not record.approval_reference:
                record.approval_reference = f"AHR-{record.id:06d}"
            if not record.company_id and record.normalized_operations_json:
                inferred_company_id = self._infer_company_id_from_operations(
                    record.normalized_operations_json
                )
                if inferred_company_id:
                    record.company_id = inferred_company_id
        return records

    def action_approve(self):
        self.write({
            "status": "approved",
            "approved_by_id": self.env.user.id,
            "approved_at": fields.Datetime.now(),
        })

    def action_reject(self):
        self.write({"status": "rejected"})

    def action_cancel(self):
        self.write({"status": "cancelled"})

    def action_mark_consumed(self, execution_result_json=None):
        vals = {
            "status": "consumed",
            "consumed_at": fields.Datetime.now(),
        }
        if execution_result_json is not None:
            vals["execution_result_json"] = execution_result_json
        self.write(vals)

    def action_execute_module_install(self):
        """Install the modules recorded in plan_json and mark this approval consumed.

        Shared by the synchronous execution path in ``module_install`` (runs inline
        in the HTTP request) and the async path, which schedules this same method
        via a one-shot ``ir.cron`` job so ``button_immediate_install()`` — which
        commits the transaction and reloads the Odoo registry — does not run inside
        the HTTP worker thread on a shared database.
        """
        self.ensure_one()
        if self.status != "approved":
            raise UserError(_(
                "Approval %(reference)s is not in an approved state (status=%(status)s); "
                "refusing to install modules."
            ) % {"reference": self.approval_reference, "status": self.status})

        try:
            plan = json.loads(self.plan_json or "{}")
        except (ValueError, TypeError):
            plan = {}
        module_names = plan.get("modules") or []
        if not module_names:
            raise UserError(_(
                "Approval %s has no 'modules' list recorded in plan_json."
            ) % self.approval_reference)

        module_model = self.env["ir.module.module"].sudo()
        targets = module_model.search([("name", "in", module_names)])
        before_states = {record.name: record.state for record in targets}
        targets.button_immediate_install()
        after_states = {
            item["name"]: item["state"]
            for item in module_model.search_read([("name", "in", module_names)], fields=["name", "state"])
        }
        results = [
            {"module": name, "state_before": before_states.get(name), "state_after": after_states.get(name)}
            for name in module_names
        ]
        self.action_mark_consumed(
            execution_result_json=json.dumps(
                {"executed_count": len(results), "modules": results},
                default=str,
                sort_keys=True,
            )
        )
        return results

    def action_execute_prune_audit_logs(self):
        """Delete expired ``agentic.request.log`` rows recorded in ``plan_json``.

        Shared execution method for the ``prune_audit_logs`` controller endpoint,
        mirroring ``action_execute_module_install``'s pattern: the approval's own
        ``plan_json`` is the source of truth for what was approved (``retention_days``),
        and the actual cutoff timestamp is (re)computed at execution time so approving
        a request days after it was submitted still deletes everything older than the
        approved retention window, not a stale cutoff frozen at submission time.
        """
        self.ensure_one()
        if self.status != "approved":
            raise UserError(_(
                "Approval %(reference)s is not in an approved state (status=%(status)s); "
                "refusing to prune audit logs."
            ) % {"reference": self.approval_reference, "status": self.status})

        try:
            plan = json.loads(self.plan_json or "{}")
        except (ValueError, TypeError):
            plan = {}
        retention_days = plan.get("retention_days")
        if not isinstance(retention_days, int) or retention_days <= 0:
            raise UserError(_(
                "Approval %s has no valid 'retention_days' recorded in plan_json."
            ) % self.approval_reference)

        log_model = self.env["agentic.request.log"].sudo()
        cutoff = fields.Datetime.now() - timedelta(days=retention_days)
        cutoff_string = fields.Datetime.to_string(cutoff)
        to_delete = log_model.search([("create_date", "<", cutoff_string)])
        deleted_count = len(to_delete)
        deleted_ids = to_delete.ids
        to_delete.unlink()

        self.action_mark_consumed(
            execution_result_json=json.dumps(
                {
                    "deleted_count": deleted_count,
                    "deleted_ids_sample": deleted_ids[:50],
                    "retention_days": retention_days,
                    "cutoff": cutoff_string,
                },
                default=str,
                sort_keys=True,
            )
        )
        return deleted_count, cutoff_string


def _render_rollback_checklist(execution_result_json):
    """Return an HTML checklist for operators from execution_result_json."""
    if not execution_result_json:
        return "<p style='color:#888;'>No execution result yet — plan has not been consumed.</p>"

    try:
        data = json.loads(execution_result_json)
    except (ValueError, TypeError):
        return "<p style='color:#c00;'>Could not parse execution result JSON.</p>"

    hints = data.get("rollback_hints", [])
    executed_count = data.get("executed_count", len(hints))

    parts = [
        "<div style='font-family:monospace;font-size:13px;'>",
        f"<p><strong>Executed operations:</strong> {executed_count}</p>",
        "<ul style='list-style:none;padding:0;'>",
    ]

    for hint in hints:
        idx = hint.get("operation_index")
        idx_label = f"Op #{idx}" if idx is not None else "Read-only"
        hint_text = hint.get("hint", "")

        created_model = hint.get("created_model")
        created_id = hint.get("created_id")
        updated_model = hint.get("updated_model")
        updated_ids = hint.get("updated_ids", [])
        previous_values = hint.get("previous_values", [])
        rollback_plan = hint.get("rollback_plan")

        li = [f"<li style='margin-bottom:14px;border-left:3px solid #adb5bd;padding-left:10px;'>"]
        li.append(f"<strong>{idx_label}</strong> — {hint_text}<br/>")

        if created_model and created_id is not None:
            li.append(
                f"<span style='color:#856404;'>&#9655; Created: "
                f"<code>{created_model}</code> id={created_id}</span><br/>"
                f"<span style='color:#555;'>To reverse: archive or delete record id={created_id} "
                f"on <code>{created_model}</code> after a new approved request.</span>"
            )

        if updated_model and updated_ids:
            ids_str = ", ".join(str(i) for i in updated_ids)
            li.append(
                f"<span style='color:#0f5132;'>&#9655; Updated: "
                f"<code>{updated_model}</code> ids=[{ids_str}]</span><br/>"
            )
            if previous_values:
                li.append("<details><summary style='cursor:pointer;color:#555;'>Previous values (expand to see reversal data)</summary><ul>")
                for pv in previous_values:
                    pv_id = pv.get("id")
                    pv_vals = pv.get("values", {})
                    li.append(f"<li>id={pv_id}: ")
                    li.append(", ".join(
                        f"<code>{k}</code>={json.dumps(v)}" for k, v in pv_vals.items()
                    ))
                    li.append("</li>")
                li.append("</ul></details>")
            if rollback_plan:
                ops = rollback_plan.get("operations", [])
                li.append(
                    f"<span style='color:#842029;'>&#9888; Rollback plan: {len(ops)} write operation(s). "
                    f"Submit as a new approved execute_plan to reverse.</span>"
                )

        li.append("</li>")
        parts.append("".join(li))

    parts += ["</ul>", "</div>"]
    return "".join(parts)


class AgenticWatchlist(models.Model):
    _name = "agentic.watchlist"
    _description = "Agentic Headless Watchlist Subscription"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True, default="Watch")
    watched_model = fields.Char(required=True, index=True)
    watched_id = fields.Integer(required=True, index=True)
    watched_fields = fields.Char(help="Comma-separated field names to include on hit (optional)")
    state = fields.Selection(
        [("active", "Active"), ("expired", "Expired")],
        required=True,
        default="active",
        index=True,
    )
    last_checked_at = fields.Datetime(
        help="Timestamp of the last check call; null = never checked"
    )
    triggered_count = fields.Integer(default=0, help="How many times a change was detected")
