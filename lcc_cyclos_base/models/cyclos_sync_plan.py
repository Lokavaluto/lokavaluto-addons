import json
import logging
import threading
import time
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

import requests
from markupsafe import Markup
from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.osv import expression
from odoo.tools.safe_eval import safe_eval
from odoo.sql_db import db_connect
from psycopg2 import Error as DatabaseError, IntegrityError, DataError
from psycopg2 import sql

from .wallet import CYCLOS_USER_SYNC_CRON, CYCLOS_USER_SYNC_TIMEOUT
from .cyclos_user_field import dump_cyclos_values, watched_path


## Only server-side workflow methods may supply this capability. RPC callers
## cannot set state, inject requests, or rewrite an applied entry's undo data.
_WORKFLOW = object()
_logger = logging.getLogger(__name__)
FROZEN_STATES = ("partial", "uncertain", "sending")
ATTENTION_STATES = ("refused", "mismatch", "failed", "partial", "uncertain", "missing")
UNREACHABLE = (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
QUEUE_LOCK = 780261510241
DEFINITION_FIELDS = frozenset({"name", "mapping_id", "wallet_domain", "never_empty",
                               "automatic", "sequence", "wallet_limit", "drain"})
CREATE_FIELDS = DEFINITION_FIELDS | {"currency_id", "direction"}


class CyclosSyncWorkflow(models.AbstractModel):
    """Keep the stored plan, requests and undo data under workflow control."""

    _name = "cyclos.sync.workflow"
    _description = "Cyclos Synchronization Workflow"

    def _workflow(self):
        """Authorize internal writes without trusting defaults from RPC."""
        context = {
            key: value for key, value in self.env.context.items()
            if not key.startswith("default_")
        }
        return self.with_context(context, _cyclos_sync_workflow=_WORKFLOW)

    def _check_workflow(self):
        if self.env.context.get("_cyclos_sync_workflow") is not _WORKFLOW:
            raise AccessError(_(
                "Synchronization records can only be changed by the "
                "synchronization workflow."
            ))

    @api.model_create_multi
    def create(self, vals_list):
        self._check_workflow()
        return super().create([{**self._workflow_defaults, **vals} for vals in vals_list])

    def write(self, vals):
        self._check_workflow()
        return super().write(vals)

    def unlink(self):
        if not (self._transient and self.env.su):
            self._check_workflow()
        return super().unlink()


class CyclosUserSync(models.Model):
    """A reusable definition and its history, never a work queue."""

    _name = "cyclos.user.sync"
    _inherit = ["cyclos.sync.workflow", "mail.thread", "mail.activity.mixin"]
    _description = "Cyclos User Synchronization Plan"

    currency_id = fields.Many2one(
        "res.alt.currency", required=True, index=True, ondelete="restrict",
        domain=[("engine", "=", "cyclos")],
        help="Currency whose wallets this plan can synchronize.",
    )
    currency_imposed = fields.Boolean(store=False, readonly=True,
                                      default=lambda self: bool(self.env.context.get("default_currency_id")))
    name = fields.Char(required=True, help="Name that identifies the synchronization plan in its list.")
    plan_title = fields.Char("Plan", related="display_name",
                             help="Name that identifies the synchronization plan in its list.")
    created_by_id = fields.Many2one("res.users", string="Created by", related="create_uid",
                                    help="Odoo user who created this plan.")
    created_on = fields.Datetime("Created on", related="create_date",
                                 help="Date and time this plan was created.")
    mapping_id = fields.Many2one("cyclos.user.mapping", required=True, index=True,
                                 ondelete="restrict", domain="[('currency_id', '=', currency_id)]",
                                 help="Mapping used to read or write Cyclos fields for this plan.")
    wallet_domain = fields.Char(required=True, default="[]",
                                help="Only existing Cyclos wallets matching this domain are eligible.")
    never_empty = fields.Boolean("Never empty fields in Cyclos", default=True,
                                 help="An empty value in Odoo leaves the Cyclos value untouched. "
                                      "For imports, an empty Cyclos value leaves the Odoo value untouched.")
    automatic = fields.Boolean(help="Run this export automatically for eligible wallets.")
    sequence = fields.Integer(default=10, help="Earlier plans run first; later plans win conflicting fields.")
    wallet_limit = fields.Integer("Wallets processed per pass", default=50, required=True,
                                  help="Maximum number of wallets processed per scheduled pass.")
    drain = fields.Boolean("Run again until caught up",
                           help="Run the scheduled action again if this plan made progress and still has eligible wallets to send.")
    direction = fields.Selection(
        [("export", "Export to Cyclos"), ("import", "Import from Cyclos")],
        required=True,
        default="export",
        help="Choose which system receives the changes.",
    )
    _workflow_defaults = dict(automatic=False, direction="export", entry_ids=[], line_ids=[])
    _sql_constraints = [
        ("automatic_export_only", "CHECK(NOT automatic OR direction = 'export')",
         "Only exports to Cyclos can be automatic."),
        ("positive_wallet_limit", "CHECK(wallet_limit > 0)", "The wallet limit must be positive."),
    ]
    entry_ids = fields.One2many("cyclos.user.sync.entry", "plan_id", string="Entries",
                               help="Wallet attempts recorded in this plan, including earlier attempts kept for review.")
    line_ids = fields.One2many("cyclos.user.sync.line", "plan_id", string="Field changes",
                              help="Field comparisons from all retained attempts in this plan.")
    refused_count = fields.Integer("Refused entries", compute="_compute_summary",
                                   help="Number of attempts rejected by a validation check or by the receiving system.")
    mismatch_count = fields.Integer("Mismatched entries", compute="_compute_summary",
                                    help="Number of exports where Cyclos accepted the writes but returned different values.")
    failed_count = fields.Integer("Failed entries", compute="_compute_summary",
                                  help="Number of attempts that could not finish because of an error, such as a connection failure.")
    partial_count = fields.Integer("Partially applied entries", compute="_compute_summary",
                                   help="Number of attempts for which Cyclos accepted some writes before the rest stopped.")
    uncertain_count = fields.Integer("Uncertain entries", compute="_compute_summary",
                                     help="Number of attempts for which Odoo could not verify the outcome of a write.")
    missing_count = fields.Integer("Missing users", compute="_compute_summary",
                                   help="Number of attempts for which Cyclos reported that the user no longer exists.")
    last_attention_signature = fields.Char(copy=False, readonly=True)

    @api.onchange("currency_id")
    def _onchange_currency_id(self):
        if self.mapping_id.currency_id != self.currency_id:
            self.mapping_id = self.currency_id.cyclos_user_mapping_id

    @api.onchange("direction")
    def _onchange_direction(self):
        if self.direction == "import":
            self.automatic = False

    def _domain(self):
        self.ensure_one()
        domain = safe_eval(self.wallet_domain)
        if not isinstance(domain, list):
            raise ValueError(_("a domain is a list, not %r") % (domain,))
        return domain

    def _scope(self):
        return expression.AND([[('alt_currency_id', '=', self.currency_id.id),
                                ('type', '=', 'cyclos'), ('cyclos_id', '!=', False)], self._domain()])

    def _domain_paths(self):
        return {leaf[0] for leaf in expression.normalize_domain(self._domain())
                if isinstance(leaf, (tuple, list)) and isinstance(leaf[0], str)}

    @api.constrains("name", "mapping_id", "currency_id", "wallet_domain", "automatic", "direction", "wallet_limit")
    def _check_definition(self):
        Wallet = self.env["res.partner.backend"]
        for plan in self:
            if not (plan.name or "").strip():
                raise ValidationError(_("Enter a plan name."))
            if not plan.currency_id or plan.currency_id.engine != "cyclos":
                raise ValidationError(_("Select a Cyclos currency."))
            if not plan.mapping_id:
                raise ValidationError(_("Select a Cyclos mapping."))
            if plan.mapping_id.currency_id != plan.currency_id:
                raise ValidationError(_("The plan mapping must belong to its currency."))
            if plan.automatic and plan.direction != "export":
                raise ValidationError(_("Only exports to Cyclos can be automatic."))
            if plan.wallet_limit <= 0:
                raise ValidationError(_("The wallet limit must be positive."))
            try:
                Wallet.sudo().search(plan._scope(), limit=1)
                if plan.automatic:
                    for path in plan._domain_paths():
                        watched_path(self.pool, Wallet._name, path)
            except (TypeError, ValueError, SyntaxError) as error:
                raise ValidationError(_("Invalid wallet synchronization domain: %s") % error) from error

    @api.model_create_multi
    def create(self, vals_list):
        """Check the effective definition before authorizing the workflow create."""
        self.check_access_rights("create")
        internal = self.env.context.get("_cyclos_sync_workflow") is _WORKFLOW
        imposed = self.env.context.get("default_currency_id")
        defaults = self.default_get(list(CREATE_FIELDS))
        definitions = []
        for vals in vals_list:
            if not vals.keys() <= CREATE_FIELDS:
                self._check_workflow()
            values = {**defaults, **vals}
            if imposed and values.get("currency_id") != imposed:
                raise ValidationError(_("Use the currency selected for this plan."))
            if values.get("automatic") and not self.env.user.has_group("base.group_system"):
                raise AccessError(_("Only administrators can configure automatic synchronization."))
            if "mapping_id" not in values and values.get("currency_id"):
                currency = self.env["res.alt.currency"].browse(values["currency_id"])
                values["mapping_id"] = currency.cyclos_user_mapping_id.id
            definition = self.new(values)
            definition._check_definition()
            if not internal:
                definition._check_action_access()
            definitions.append(values)
        model = self._workflow().with_context(mail_create_nosubscribe=True)
        plans = super(CyclosUserSync, model).create(definitions).with_env(self.env)
        if not (internal and self.env.context.get("cyclos_sync_migration")):
            for plan in plans:
                plan._message_subscribe(partner_ids=plan.create_uid.partner_id.ids)
        plans.filtered("automatic").currency_id._cyclos_mapping_changed()
        return plans

    def write(self, vals):
        if self.env.context.get("_cyclos_sync_workflow") is not _WORKFLOW:
            if not vals.keys() <= DEFINITION_FIELDS:
                self._check_workflow()
            for plan in self.sorted("id"):
                plan._checked_action()
                plan._check_not_applying()
                if "wallet_domain" in vals:
                    plan._check_definition_scope(vals["wallet_domain"])
            if ("automatic" in vals or ("mapping_id" in vals and any(self.mapped("automatic")))) \
                    and not self.env.user.has_group("base.group_system"):
                raise AccessError(_("Only administrators can configure automatic synchronization."))
            return self._workflow().write(vals)
        running = self.filtered("automatic")
        result = super().write(vals)
        if vals.keys() & DEFINITION_FIELDS:
            (running | self.filtered("automatic")).currency_id._cyclos_mapping_changed()
        return result

    def unlink(self):
        self.check_access_rights("unlink")
        self.check_access_rule("unlink")
        for plan in self.sorted("id"):
            plan._checked_action()
            plan._check_not_applying()
            if plan.sudo().entry_ids:
                raise UserError(_("A plan with journal entries cannot be deleted."))
        currencies = self.filtered("automatic").currency_id
        result = super(CyclosUserSync, self._workflow()).unlink()
        currencies._cyclos_mapping_changed()
        return result

    def copy(self, default=None):
        """Duplicate only the definition; caller defaults cannot transfer workflow data."""
        self._checked_action()
        values = {name: self[name] for name in DEFINITION_FIELDS - {"name", "automatic", "mapping_id"}}
        return self._workflow().create(dict(
            values, currency_id=self.currency_id.id, direction=self.direction, automatic=False,
            mapping_id=self.mapping_id.id, name=_("%s (copy)") % self.display_name,
        )).with_env(self.env)

    def action_copy_mapping(self):
        """Give this plan an independent copy without changing the currency default."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators can copy mappings."))
        self._checked_action()
        self._check_not_applying()
        self.mapping_id = self.mapping_id.copy()
        return True

    def action_duplicate(self):
        """Duplicate selected plans using the same checks as a single copy."""
        copies = self.browse()
        for plan in self.sorted("id"):
            copies |= plan.copy()
        if len(copies) == 1:
            return copies._form_action()
        if copies:
            action = self.env["ir.actions.actions"]._for_xml_id("lcc_cyclos_base.action_cyclos_user_sync")
            action["domain"] = [("id", "in", copies.ids)]
            return action
        return False

    def _latest_attention(self):
        latest = {}
        for entry in self.entry_ids.sorted("id"):
            latest[entry.wallet_id.id or -entry.id] = entry
        return [entry for entry in latest.values() if entry.state in ATTENTION_STATES]

    @api.depends("entry_ids.state", "entry_ids.wallet_id")
    def _compute_summary(self):
        for plan in self:
            states = Counter(entry.state for entry in plan._latest_attention())
            for state in ATTENTION_STATES:
                plan[f"{state}_count"] = states[state]

    def _notify_attention(self):
        """Notify once per changed set of outstanding outcomes, not per attempt."""
        if not self:
            return
        Entry = self.env["cyclos.user.sync.entry"].sudo()
        labels = dict(Entry.fields_get(["state"])["state"]["selection"])
        for plan in self.sudo().sorted("id"):
            errors = plan._latest_attention()
            signature = sha256(json.dumps(sorted({
                (entry.wallet_id.id or 0, entry.state, entry.error or "") for entry in errors
            })).encode()).hexdigest() if errors else False
            if signature == plan.last_attention_signature:
                continue
            plan._workflow().last_attention_signature = signature
            if not errors:
                continue
            counts = Counter(entry.state for entry in errors)
            links = Markup(", ").join(
                Markup('<a href="/web#id=%s&amp;model=cyclos.user.sync.entry&amp;view_type=form">%s</a>')
                % (entry.id, entry.id) for entry in errors[:20]
            )
            plan.with_context(mail_notify_author=True, mail_notify_force_send=False,
                              mail_create_nosubscribe=True).message_post(
                body=Markup("<p>%s</p><p>%s</p><p>%s %s</p>") % (
                    _("This synchronization plan has entries that need attention."),
                    ", ".join(f"{labels[state]}: {count}" for state, count in sorted(counts.items())),
                    _("Entries to review:"), links,
                ), message_type="comment", subtype_xmlid="mail.mt_comment",
            )

    def action_attention_entries(self):
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        action = self.env["ir.actions.actions"]._for_xml_id("lcc_cyclos_base.action_cyclos_user_sync_entry")
        action["domain"] = [("id", "in", [entry.id for entry in self._latest_attention()])]
        return action

    def action_suspend(self):
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators can configure automatic synchronization."))
        if self.automatic:
            self.write({"automatic": False})
        return True

    def action_blocked_wallets(self):
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        self.currency_id.check_access_rights("write")
        self.currency_id.check_access_rule("write")
        wallets = self.env["res.partner.backend"].search(self._scope())
        history = self.sudo()._retry_history([("wallet_id", "in", wallets.ids)])
        blocked = self._missing_wallets(history)
        blocked.update(wallet.id for wallet in wallets.sudo()
                       if wallet.cyclos_user_values and wallet.cyclos_user_values == wallet.cyclos_user_values_refused)
        action = self.env["ir.actions.actions"]._for_xml_id("lcc_lokavaluto_app_connection.action_wallet_view")
        action["domain"] = [("id", "in", list(blocked))]
        return action

    @api.model
    def _retry_history(self, domain):
        """Export evidence shared by the queue, the blocked list and retention."""
        return self.env["cyclos.user.sync.entry"].search(domain + [
            ("plan_id.direction", "=", "export"), "|", ("automatic", "=", True),
            ("state", "in", ("applied", "missing")),
        ], order="write_date desc, id desc")

    @staticmethod
    def _missing_wallets(history):
        latest = {}
        for entry in history:
            if entry.state in ("applied", "missing"):
                latest.setdefault(entry.wallet_id.id, entry)
        return {wid for wid, entry in latest.items() if entry.state == "missing"
                and entry.remote_id == entry.wallet_id.cyclos_id
                and entry._connection_matches(entry.wallet_id.alt_currency_id)}

    def _manual_previews(self):
        return self.env["cyclos.user.sync.preview"].sudo().search([
            ("plan_id", "=", self.id), ("automatic", "=", False),
        ])

    def _check_not_applying(self):
        if "applying" in self._manual_previews().mapped("state"):
            raise UserError(_("Wait for the current preview to finish applying."))

    def action_preview(self):
        """Resume scheduled work or replace a finished comparison with a fresh read."""
        self._checked_action()
        previews = self._manual_previews()
        active = previews.filtered("in_progress")
        if active:
            return active.with_env(self.env)._dialog_action()
        previews._workflow().unlink()
        wallets = self.env["res.partner.backend"].sudo().search(self._scope(), order="id").with_env(self.env)
        if wallets:
            wallets._check_cyclos_wallet_write_access()
            preview = self._make_preview(wallets)
            if len(wallets) == 1:
                preview.entry_ids._build()
                preview._workflow().state = "ready"
            else:
                self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()
            return preview._dialog_action()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Cyclos user synchronization"),
                "message": _("No existing Cyclos wallet matches the scope."),
                "type": "warning",
            },
        }

    def _form_action(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.display_name,
            "res_model": self._name,
            "res_id": self.id,
            "views": [(self.env.ref("lcc_cyclos_base.cyclos_user_sync_view_form").id, "form")],
        }

    @api.model
    def _import_notification(self, mapping, wallet):
        """Count configured mappings, across the union of groups for bulk plans."""
        ## As with export's stored computation, read administrator-only mapping
        ## configuration; the wallet and contact keep their own access checks.
        mapping = mapping.sudo()
        if wallet:
            chosen, skipped = mapping._cyclos_user_lines(
                wallet.cyclos_group_id
            )._cyclos_import_selection()
            count = len(chosen)
        else:
            winners, omissions = set(), {}
            groups = mapping.line_ids.group_ids
            for group in [self.env["cyclos.group"], *groups]:
                chosen, skipped = mapping._cyclos_user_lines(
                    group
                )._cyclos_import_selection()
                winners.update(line.id for line, _target in chosen)
                omissions.update({line.id: (line, kind, reason)
                                  for line, kind, reason in skipped})
            skipped = [item for key, item in omissions.items() if key not in winners]
            count = len(winners)
        counts = {
            "importable": count,
            "export_only": sum(kind == "export_only" for _, kind, _ in skipped),
            "duplicate": sum(kind == "duplicate" for _, kind, _ in skipped),
        }
        message = _("Mapping lines: %(importable)s importable, %(export_only)s export-only, "
                    "%(duplicate)s duplicate.") % counts
        if not wallet:
            message += " " + _("Counts cover the union of all groups. Per-wallet differences "
                               "appear as the entries are built.")
        return message, self._format_import_notes(skipped)

    @staticmethod
    def _format_import_notes(skipped):
        """Describe skipped line paths without including member profile values."""
        return "\n".join(f"{line.name} → {line.value}: {reason}"
                         for line, _kind, reason in skipped)

    def _action_wallets(self):
        return self.env["res.partner.backend"].sudo().search(self._scope(), limit=2).with_env(self.env)

    def _check_action_access(self):
        wallets = self._action_wallets()
        if len(wallets) == 1:
            wallets._check_cyclos_wallet_write_access()
        else:
            self.currency_id.check_access_rights("write")
            self.currency_id.check_access_rule("write")
        return len(wallets) == 1

    def _checked_action(self):
        """Serialize changes to the definition and its interactive preview."""
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        self.env.cr.execute(
            "SELECT id FROM cyclos_user_sync WHERE id = %s FOR UPDATE", [self.id]
        )
        self.invalidate_recordset()
        return self._check_action_access()

    def _check_definition_scope(self, domain):
        """Require currency write access before expanding a one-wallet plan."""
        try:
            proposed = self.new({"currency_id": self.currency_id.id, "wallet_domain": domain})
            wallets = self.env["res.partner.backend"].sudo().search(proposed._scope(), limit=2)
        except (TypeError, ValueError, SyntaxError) as error:
            raise ValidationError(_("Invalid wallet synchronization domain: %s") % error) from error
        if wallets - self._action_wallets():
            self.currency_id.check_access_rights("write")
            self.currency_id.check_access_rule("write")

    def _make_preview(self, wallets, automatic=False):
        notes = False
        if self.direction == "import":
            _message, notes = self._import_notification(self.mapping_id, wallets if len(wallets) == 1 else None)
        return self.env["cyclos.user.sync.preview"]._workflow().create({
            "plan_id": self.id, "automatic": automatic, "import_notes": notes,
            "build_company_ids": self.env.companies.ids, "queued_by_id": self.env.uid,
            "entry_ids": [fields.Command.create({"wallet_id": wallet.id, "holder_id": wallet.partner_id.id,
                                                "group_id": wallet.cyclos_group_id.id}) for wallet in wallets],
        }).with_env(self.env)

    @api.model
    @contextmanager
    def _queue_lock(self):
        """Hold the advisory lock on a separate transaction for the whole send."""
        ## Use a real lock cursor even under Odoo's TestCursor. Unit tests can
        ## contend for it, but TestCursor.commit() does not commit the work.
        with db_connect(self.env.cr.dbname).cursor() as lock_cr:
            lock_cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [QUEUE_LOCK])
            yield lock_cr.fetchone()[0]

    @api.model
    def _process_queue(self, batch):
        with self._queue_lock() as locked:
            if locked:
                self._run_queue(batch)

    def _run_queue(self, batch):
        """Advance interactive previews, then compare due wallets once per pass."""
        Entry = self.env["cyclos.user.sync.entry"]
        Preview = self.env["cyclos.user.sync.preview"]
        Wallet = self.env["res.partner.backend"]
        interrupted = Entry.search([("state", "=", "sending")])
        interrupted._workflow().write({
            "state": "uncertain", "error": _("Sending was interrupted before the outcome was recorded."),
        })
        if interrupted:
            interrupted._invalidate_sent_values()
            self.env["cyclos.user.sync.preview.wallet"].search([
                ("log_id", "in", interrupted.ids),
            ])._workflow().write({"state": "uncertain", "error": interrupted[0].error})
        touched = interrupted.plan_id
        ## A previous worker may have committed automatic scratch rows with a send marker.
        Preview.search([("automatic", "=", True)])._workflow().unlink()
        manual = [("automatic", "=", False), ("state", "in", ("reading", "applying"))]
        previews = Preview.search(manual)
        plans = self.search([("automatic", "=", True), ("currency_id.active", "=", True)], order="sequence, id")
        attempts = self._retry_history([("wallet_id.cyclos_user_sync_needed", "=", True)])
        latest = {}
        for entry in attempts:
            latest.setdefault(entry.wallet_id.id, entry)
        retries = {wid: e for wid, e in latest.items()
                   if e.automatic and e.state in ("failed", "partial", "uncertain")}
        blocked = self._missing_wallets(attempts)
        taken = set()
        progress = set()
        for plan in plans:
            due = expression.AND([plan._scope(), [("cyclos_user_sync_needed", "=", True),
                                                  ("id", "not in", list(taken | blocked))]])
            ## Failed reads have no journal entry. The wallet error keeps them behind fresh work.
            fresh = Wallet.search(due + [("id", "not in", list(retries)), ("cyclos_user_sync_error", "=", False)],
                                  order="id", limit=plan.wallet_limit)
            remaining = plan.wallet_limit - len(fresh)
            if remaining:
                eligible = set(Wallet.search(due + [("id", "in", list(retries))]).ids)
                fresh |= Wallet.browse([wid for wid in reversed(retries) if wid in eligible][:remaining])
                if len(fresh) < plan.wallet_limit:
                    fresh |= Wallet.search(due + [("id", "not in", fresh.ids)], order="id",
                                           limit=plan.wallet_limit - len(fresh))
            if fresh:
                previews |= plan._make_preview(fresh, automatic=True)
                taken.update(fresh.ids)
        unreachable = set()
        build_seconds = []
        testing = getattr(threading.current_thread(), "testing", False)
        for preview in previews:
            plan = preview.plan_id
            automatic = preview.automatic
            currency_id = plan.currency_id.id
            reading = preview.state == "reading"
            local_apply = plan.direction == "import" and not reading
            limit = plan.wallet_limit if automatic else min(batch, plan.wallet_limit)
            for entry in preview._remaining()[:limit]:
                if currency_id in unreachable and not local_apply:
                    break
                offline = False
                if reading:
                    began = time.monotonic()
                    offline = entry._queue_as_actor("_build")
                    build_seconds.append(time.monotonic() - began)
                if automatic or not reading:
                    touched |= plan
                    if automatic and entry.state == "failed":
                        wallet = entry.wallet_id
                        wallet._cyclos_record_sync_error(entry.error, wallet.cyclos_user_values_refused)
                    elif entry.state not in ("changed", "failed"):
                        offline = entry._queue_as_actor("_apply", durable=not testing)
                if automatic and entry.state in ("applied", "unchanged"):
                    progress.add(plan.id)
                if not automatic:
                    batch -= 1
                if offline:
                    unreachable.add(currency_id)
                if not testing:
                    self.env.cr.commit()
            if automatic:
                preview._workflow().unlink()
            elif not preview._remaining():
                preview._workflow().state = "ready" if reading else "done"
        if build_seconds:
            _logger.info(
                "Cyclos plans: built %s entries in %.1f s (%.2f s per entry)",
                len(build_seconds), sum(build_seconds),
                sum(build_seconds) / len(build_seconds),
            )
        touched._notify_attention()
        drain = any(plan.drain and plan.id in progress and plan.currency_id.id not in unreachable
                    and Wallet.search_count(expression.AND([plan._scope(), [
                             ("cyclos_user_sync_needed", "=", True),
                             ("id", "not in", list(taken | blocked)),
                         ]]), limit=1) for plan in plans)
        if drain or Preview.search_count(manual + ["|", ("plan_id.currency_id", "not in", list(unreachable)),
                                                   "&", ("direction", "=", "import"), ("state", "=", "applying")]):
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()

    def _queue_event_time(self):
        """Use database wall time, not the transaction start or worker clock."""
        self.env.cr.execute("SELECT EXTRACT(epoch FROM clock_timestamp())::double precision")
        return self.env.cr.fetchone()[0]


class CyclosUserSyncPreview(models.TransientModel):
    """A plan's comparison with Cyclos, reviewed before Apply; never the journal."""

    _name = "cyclos.user.sync.preview"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos synchronization preview"
    _transient_max_hours = 24
    _rec_name = "plan_id"
    _workflow_defaults = dict(state="reading", automatic=False, entry_ids=[], line_ids=[],
                              apply_company_ids=False, import_notes=False)
    plan_id = fields.Many2one("cyclos.user.sync", required=True, index=True, ondelete="cascade",
                              help="Synchronization plan that recorded this wallet attempt.")
    automatic = fields.Boolean(index=True)
    direction = fields.Selection(related="plan_id.direction")
    queued_by_id = fields.Many2one("res.users", required=True)
    build_company_ids = fields.Json("Companies selected for import preview")
    apply_company_ids = fields.Json("Companies selected for import apply")
    import_notes = fields.Text("Mappings not imported", help="Mapping lines skipped during import and why.")
    state = fields.Selection([("reading", "Reading"), ("ready", "Ready"), ("applying", "Applying"),
                              ("done", "Done")], required=True, index=True, help="Current stage of this preview.")
    entry_ids = fields.One2many("cyclos.user.sync.preview.wallet", "preview_id", string="Wallets",
                                help="Wallets selected for this preview.")
    line_ids = fields.One2many("cyclos.user.sync.preview.line", "preview_id", string="Field changes",
                               help="Fields compared in this preview.")
    in_progress = fields.Boolean("In progress", compute="_compute_summary", help="Refresh while reading or applying.")
    can_apply = fields.Boolean("Can apply", compute="_compute_summary")
    pending_count = fields.Integer("To read", compute="_compute_summary", help="Wallets waiting for a Cyclos read.")
    ready_count = fields.Integer("To apply", compute="_compute_summary", help="Wallets with changes to apply.")
    unchanged_count = fields.Integer("Unchanged", compute="_compute_summary", help="Wallets requiring no writes.")
    refused_count = fields.Integer("Refused", compute="_compute_summary", help="Wallets refused by Odoo or Cyclos.")
    missing_count = fields.Integer("Missing in Cyclos", compute="_compute_summary", help="Users not found in Cyclos.")
    failed_count = fields.Integer("Failed reads", compute="_compute_summary", help="Wallets that could not be read.")
    changed_count = fields.Integer("Changed since the preview", compute="_compute_summary", help="Wallets skipped after a change.")
    fill_count = fields.Integer("Fields to fill", compute="_compute_summary",
                                help="Number of field comparisons that propose filling an empty value in the receiving system.")
    replace_count = fields.Integer("Fields to replace", compute="_compute_summary",
                                   help="Number of field comparisons that propose replacing one non-empty value with another.")
    empty_count = fields.Integer("Fields to empty", compute="_compute_summary",
                                 help="Number of field comparisons that propose clearing an existing value.")
    keep_count = fields.Integer("Fields kept", compute="_compute_summary",
                                help="Number of field comparisons that keep the existing value because the incoming value is empty and protected.")

    @api.depends("state", "entry_ids.state", "entry_ids.line_ids.action")
    def _compute_summary(self):
        for preview in self:
            states = Counter(preview.entry_ids.mapped("state"))
            actions = Counter(preview.entry_ids.line_ids.mapped("action"))
            preview.in_progress = preview.state in ("reading", "applying")
            preview.can_apply = preview.state == "ready" and any(states[key] for key in ("ready", "refused", "missing"))
            for key in ("pending", "ready", "unchanged", "refused", "missing", "failed", "changed"):
                preview[f"{key}_count"] = states[key]
            for key in ("fill", "replace", "empty", "keep"):
                preview[f"{key}_count"] = actions[key]

    def _remaining(self):
        if self.state == "reading":
            return self.entry_ids.filtered(lambda row: row.state == "pending")
        return self.entry_ids.filtered(lambda row: not row.log_id and row.state in ("ready", "refused", "missing"))

    def _check_owner(self):
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        if self.automatic or self.create_uid != self.env.user:
            raise AccessError(_("Only the preview creator can perform this action."))

    def _dialog_action(self):
        self._check_owner()
        return {
            "type": "ir.actions.act_window", "name": _("Preview"),
            "res_model": self._name, "res_id": self.id, "views": [(False, "form")],
            "target": "new", "context": {"dialog_size": "extra-large"},
        }

    def action_close(self):
        self._check_owner()
        self.plan_id._checked_action()
        self.plan_id._check_not_applying()
        self._workflow().unlink()
        return {"type": "ir.actions.act_window_close"}

    def action_apply(self):
        self._check_owner()
        plan = self.plan_id
        plan._checked_action()
        self.invalidate_recordset()
        rows = self.env["cyclos.user.sync.preview.wallet"].sudo().search([
            ("preview_id", "=", self.id),
        ]).with_env(self.env)
        rows.check_access_rule("read")
        if not self.can_apply:
            raise UserError(_("There are no ready entries to apply."))
        if len(rows) > 1:
            plan.currency_id.check_access_rights("write")
            plan.currency_id.check_access_rule("write")
        rows.wallet_id._check_cyclos_wallet_write_access()
        values = {"state": "applying", "apply_company_ids": self.env.companies.ids}
        if len(rows) == 1:
            with plan._queue_lock() as locked:
                if not locked:
                    raise UserError(_("A synchronization pass is running; apply again in a moment."))
                self._workflow().write(values)
                rows._apply()
                self._workflow().state = "done"
                plan._notify_attention()
        else:
            self._workflow().write(values)
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()
        return self._dialog_action()


class CyclosSyncSnapshot(models.AbstractModel):
    """Wallet and connection identity shared by previews and journal entries."""
    _name = "cyclos.sync.snapshot"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos synchronization snapshot"
    wallet_id = fields.Many2one(
        "res.partner.backend", string="Wallet", index=True, ondelete="set null",
        help="Wallet this attempt compares or updates.",
    )
    holder_id = fields.Many2one("res.partner", string="Holder", help="Contact who held the wallet when this attempt was built.")
    group_id = fields.Many2one("cyclos.group", string="Cyclos group",
                              help="Cyclos user group used to choose the mapping lines for this attempt.")
    values_snapshot = fields.Text("Computed values at build time")
    remote_id = fields.Char("Cyclos user ID")
    server_url = fields.Char("Cyclos server at build time")
    login_fingerprint = fields.Char("Cyclos login fingerprint at build time")
    principal_type = fields.Char("Cyclos login type at build time")
    requests = fields.Json("Stored requests")
    read_started_at = fields.Float("Cyclos read time for this plan entry")
    odoo_writes = fields.Json("Stored Odoo field changes")
    import_notes = fields.Text("Mappings skipped for this wallet", help="Mapping lines not imported for this wallet and why.")
    error = fields.Text("Error", help="Reason this attempt could not finish or needs attention.")

    @staticmethod
    def _login_fingerprint(currency):
        return sha256((currency.sudo().cyclos_server_login or "").encode()).hexdigest()

    def _connection_matches(self, currency):
        return (currency.cyclos_server_url == self.server_url
                and self.login_fingerprint == self._login_fingerprint(currency)
                and self.principal_type == currency.cyclos_server_principal_type)

    def _request_data(self):
        self.ensure_one()
        return [dict(method=r["method"], entrypoint=r["entrypoint"], data=json.loads(r["body"]))
                if "body" in r else r for r in self.requests or ()]

    @api.depends("line_ids.action")
    def _compute_change_count(self):
        for entry in self:
            entry.change_count = sum(line.action != "keep" for line in entry.line_ids)


class CyclosUserSyncEntry(models.Model):
    """One actual attempt, including the durable marker during a send."""

    _name = "cyclos.user.sync.entry"
    _inherit = "cyclos.sync.snapshot"
    _description = "Cyclos User Synchronization Entry"
    automatic = fields.Boolean(index=True, help="This attempt was created by automatic sending.")

    plan_id = fields.Many2one(
        "cyclos.user.sync", required=True, index=True, ondelete="cascade",
        help="Synchronization plan that recorded this wallet attempt.",
    )
    state = fields.Selection(
        [
            ("sending", "Sending"),
            ("applied", "Applied"),
            ("refused", "Refused"),
            ("mismatch", "Written but not matching"),
            ("failed", "Failed"),
            ("partial", "Partially applied"),
            ("uncertain", "Outcome uncertain"),
            ("missing", "Missing in Cyclos"),
        ],
        required=True,
        index=True,
        help="A refusal or mismatch is not retried automatically until the values change. Failed, partial and uncertain automatic attempts are compared again on a later pass. A missing user is not retried. Manual plans never retry on their own.",
    )
    accepted_count = fields.Integer("Accepted requests", help="Number of write requests Cyclos accepted for this wallet attempt.")
    sending_token = fields.Char("Current Cyclos send marker")
    written_count = fields.Integer("Odoo fields written", help="Number of Odoo fields changed by this import attempt.")
    direction = fields.Selection(related="plan_id.direction")
    change_count = fields.Integer("Changes", compute="_compute_change_count", store=True,
                                  help="Number of fields to fill, replace or empty for this wallet; kept values are not counted.")
    requests_text = fields.Text("Stored requests", compute="_compute_payload_text",
                                help="Exact writes prepared for Cyclos, in the order Odoo sends them.")
    odoo_writes_text = fields.Text("Stored Odoo field changes", compute="_compute_payload_text",
                                   help="Odoo values recorded before import and the values the import proposes to write.")
    line_ids = fields.One2many(
        "cyclos.user.sync.line", "entry_id", string="Field changes",
        help="Fields compared for this wallet, with the original values and the planned action.",
    )
    _workflow_defaults = dict(
        wallet_id=False, holder_id=False, group_id=False,
        values_snapshot=False, remote_id=False, server_url=False, login_fingerprint=False,
        principal_type=False, accepted_count=0, requests=False,
        sending_token=False, read_started_at=0,
        odoo_writes=False, import_notes=False, written_count=0,
        error=False, line_ids=[],
    )

    def _is_frozen(self):
        return self.state in FROZEN_STATES or bool(self.accepted_count or self.written_count) or (
            self.state == "applied" and bool(self.requests)
        )

    def _invalidate_sent_values(self):
        """Cyclos may have kept a write even if Odoo later returns to the old value."""
        for entry in self:
            if entry.direction != "export" or entry.state not in ("partial", "uncertain", "mismatch"):
                continue
            wallet = entry.wallet_id
            if not wallet or not wallet.cyclos_user_values_sent:
                continue
            sent = json.loads(wallet.cyclos_user_values_sent)
            attempted = {line.name for line in entry.line_ids if line.action != "keep"}
            if attempted.intersection(sent):
                wallet.cyclos_user_values_sent = dump_cyclos_values({
                    name: value for name, value in sent.items() if name not in attempted
                })

    @api.depends("requests", "odoo_writes")
    def _compute_payload_text(self):
        """Render the saved payloads without changing what Apply will replay."""
        for entry in self:
            entry.requests_text = "\n\n".join(
                f"{request['method']} {request['entrypoint']}\n"
                + json.dumps(request["data"], ensure_ascii=False, indent=2)
                for request in entry._request_data()
            )
            entry.odoo_writes_text = (
                json.dumps(entry.odoo_writes, ensure_ascii=False, indent=2)
                if entry.odoo_writes else False
            )


class CyclosUserSyncPreviewWallet(models.TransientModel):
    _name = "cyclos.user.sync.preview.wallet"
    _inherit = "cyclos.sync.snapshot"
    _description = "Cyclos wallet preview"
    _transient_max_hours = 48
    _rec_name = "wallet_id"
    local_group_id = fields.Many2one("cyclos.group")
    remote_group = fields.Json()
    group_name = fields.Char("Cyclos group", help="Cyclos user group used to choose the mapping lines for this attempt.")
    preview_id = fields.Many2one("cyclos.user.sync.preview", required=True, index=True, ondelete="cascade")
    plan_id = fields.Many2one(related="preview_id.plan_id")
    automatic = fields.Boolean(related="preview_id.automatic")
    log_id = fields.Many2one("cyclos.user.sync.entry", string="Attempt", ondelete="set null",
                             help="Journal entry created on Apply.")
    accepted_count = fields.Integer(related="log_id.accepted_count")
    written_count = fields.Integer(related="log_id.written_count")
    address_enabled_fields = fields.Json("Cyclos address fields at build time")
    line_ids = fields.One2many("cyclos.user.sync.preview.line", "entry_id", string="Field changes")
    change_count = fields.Integer("Changes", compute="_compute_change_count",
                                  help="Number of fields to fill, replace or empty for this wallet; kept values are not counted.")
    state = fields.Selection([
        ("pending", "To read"), ("unchanged", "Unchanged"), ("ready", "To apply"),
        ("changed", "Changed since the preview"), ("refused", "Refused"), ("missing", "Missing in Cyclos"),
        ("failed", "Failed"), ("applied", "Applied"), ("partial", "Partially applied"),
        ("uncertain", "Outcome uncertain"), ("mismatch", "Written but not matching"),
    ], required=True, help="Status of this wallet in the preview.")
    _workflow_defaults = dict(state="pending", log_id=False, requests=[], odoo_writes=[], line_ids=[],
                              local_group_id=False, remote_group=False, group_name=False,
                              error=False, address_enabled_fields=False, values_snapshot=False,
                              remote_id=False, login_fingerprint=False, principal_type=False, server_url=False,
                              read_started_at=0, import_notes=False)

    def _queue_as_actor(self, operation, **kwargs):
        """Run imports under the requester's rights; record any access refusal."""
        if self.plan_id.direction != "import":
            row = self if self.automatic else self.with_user(self.preview_id.create_uid).sudo()
            return getattr(row, operation)(**kwargs)
        user = self.preview_id.queued_by_id
        if not user or (not user.active and user.id != SUPERUSER_ID):
            self._record_error(_("The import requester is no longer available."), "refused")
            return
        companies = (self.preview_id.build_company_ids if operation == "_build"
                     else self.preview_id.apply_company_ids)
        if not companies or set(companies) - set(user.company_ids.ids):
            self._record_error(_("The selected companies are no longer available for this import."), "refused")
            return
        try:
            with self.env.cr.savepoint():
                actor_entry = self.with_user(user).with_context(allowed_company_ids=companies)
                return getattr(actor_entry, operation)(**kwargs)
        except AccessError as error:
            self._record_error(error, "refused")

    def _import_blocked_by_auto(self, currency):
        """Refuse imports while changes could trigger unreviewed exports."""
        if self.plan_id.direction == "import" and self.wallet_id and self.wallet_id._cyclos_running_plans():
            self._record_error(_("A running automatic plan covers this wallet; stop it before importing."), "refused")
            return True
        return False

    def _lock(self):
        """Serialize changes to this entry and discard cached pre-lock state."""
        self.ensure_one()
        self.env.cr.execute(
            "SELECT id FROM cyclos_user_sync_preview_wallet WHERE id = %s FOR UPDATE", [self.id]
        )
        self.invalidate_recordset()

    def _lock_currency(self):
        """Lock and refresh currency settings before making a Cyclos call."""
        currency = self.plan_id.currency_id
        self.env.cr.execute(
            "SELECT id FROM res_alt_currency WHERE id = %s FOR SHARE", [currency.id]
        )
        currency.invalidate_recordset()
        return currency

    def _auto_disabled(self, currency):
        """Return whether the entry should wait for automatic sending to resume."""
        return self.automatic and not self.plan_id.automatic

    def _target_matches(self):
        """Return whether the entry still points to a Cyclos user on its currency."""
        wallet = self.wallet_id
        return bool(
            wallet and wallet.type == "cyclos" and wallet.cyclos_id
            and wallet.alt_currency_id == self.plan_id.currency_id
            and wallet.filtered_domain(self.plan_id._scope())
        )

    def _mark_stale(self):
        """Record that the local wallet no longer matches the plan."""
        if self.accepted_count:
            self._record_error(_("The Cyclos wallet has changed."), "partial")
            return
        if self.log_id:
            ## A local change during the durable marker commit prevented any send.
            self.log_id.sudo()._workflow().unlink()
        self._workflow().write({"state": "changed", "error": _("The Cyclos wallet has changed.")})

    def _build(self):
        """Build a pending entry and log how long reading and comparing took."""
        pending = self.state == "pending"
        began = time.monotonic()
        offline = self._build_pending()
        if pending:
            self._log_build(time.monotonic() - began)
        return offline

    def _log_build(self, seconds):
        """Log this entry's build time and the manual plan's once nothing is pending."""
        plan = self.plan_id
        _logger.debug(
            "Cyclos plan #%s (%s): wallet %s built in %.3f s, state %s, %s change(s)",
            plan.id, plan.direction, self.wallet_id.id, seconds, self.state,
            self.change_count,
        )
        if self.automatic:
            return  ## The queue logs the current pass, not the plan's entire history.
        ## Count as superuser: the requester of an import may not see every entry.
        entries = self.preview_id.sudo().entry_ids
        states = Counter(entries.mapped("state"))
        if states["pending"]:
            return
        first_read = min(filter(None, entries.mapped("read_started_at")), default=0)
        _logger.info(
            "Cyclos plan #%s (%s): all %s entries built, %.1f s after its first "
            "Cyclos read (%s)",
            plan.id, plan.direction, len(entries),
            plan._queue_event_time() - first_read if first_read else 0,
            ", ".join(f"{state}: {count}" for state, count in sorted(states.items())),
        )

    def _build_pending(self):
        """Read fresh Cyclos data for a pending entry without sending changes."""
        self._lock()
        if self.state != "pending":
            return
        currency = self._lock_currency()
        if self._auto_disabled(currency) or self._import_blocked_by_auto(currency):
            return
        wallet = self.wallet_id
        if not self._target_matches():
            self._mark_stale()
            return
        wallet._check_cyclos_wallet_write_access()
        line_commands = [fields.Command.clear()]
        vals: dict[str, object] = {"line_ids": line_commands, "requests": [], "error": False}
        vals["read_started_at"] = self.plan_id._queue_event_time()
        vals["local_group_id"] = wallet.cyclos_group_id.id
        try:
            remote = wallet._cyclos_read_group(timeout=CYCLOS_USER_SYNC_TIMEOUT)
            group = currency._cyclos_group(remote, persist=self.automatic)
            vals.update(remote_group=remote, group_name=remote.get("name") or remote.get("internalName") or remote["id"])
            if self.automatic and wallet.cyclos_group_id != group:
                wallet.cyclos_group_id = group
                vals["local_group_id"] = group.id
        except (AccessError, DatabaseError):
            raise
        except Exception as error:
            self._record_error(error, self._error_state(error, user_request=True), vals)
            return isinstance(error, UNREACHABLE)
        if not self._target_matches():
            self._mark_stale()
            return
        if wallet.cyclos_group_id != group:
            ## Evaluate a changed membership without writing during interactive review.
            wallet = wallet.new({"cyclos_group_id": group.id}, origin=wallet)
            if ("cyclos_group_id" in self.plan_id._domain_paths()
                    and not wallet.filtered_domain(self.plan_id._domain())):
                self._mark_stale()
                return
        vals.update(
            remote_id=wallet.cyclos_id,
            server_url=wallet.alt_currency_id.cyclos_server_url,
            login_fingerprint=self._login_fingerprint(currency),
            principal_type=currency.cyclos_server_principal_type,
            holder_id=self.wallet_id.partner_id.id,
            group_id=group.id,
        )
        try:
            plan = self.plan_id
            if self.plan_id.direction == "import":
                vals["odoo_writes"] = []
                chosen, skipped = plan.mapping_id.sudo()._cyclos_user_lines(
                    group
                )._cyclos_import_selection()
                lines, vals["odoo_writes"], unavailable = wallet._cyclos_prepare_import(chosen, plan.never_empty)
                sources = {}
                expressions = {
                    mapping.name: f"partner_id.{name}" if role == "contact" else name
                    for mapping, (role, name) in chosen
                }
                vals["import_notes"] = self.plan_id._format_import_notes(skipped + unavailable)
                planned_requests = []
            else:
                values, sources = self._values_and_sources(wallet)
                vals["values_snapshot"] = dump_cyclos_values(values)
                lines, planned_requests, enabled_fields = wallet._cyclos_prepare_user_fields(values, sources)
                expressions = {
                    mapping.name: mapping.value
                    for source in set(sources.values())
                    for mapping in source.mapping_id._cyclos_user_lines(group)
                    if sources.get(mapping.name) == source
                }
                vals["address_enabled_fields"] = enabled_fields
        except (AccessError, DatabaseError):
            raise
        except Exception as error:
            self._record_error(error, self._error_state(error, user_request=True), vals)
            return isinstance(error, UNREACHABLE)
        for line in lines:
            name = line["name"]
            line_commands.append(fields.Command.create(dict(
                line, source_plan_id=sources.get(name, plan).id, expression=expressions.get(name, False),
            )))
        stored = [
            dict(method=r["method"], entrypoint=r["entrypoint"], body=json.dumps(r["data"]))
            for r in planned_requests
        ]
        state = "ready" if stored or vals.get("odoo_writes") else "unchanged"
        self._workflow().write(dict(vals, requests=stored, state=state))

    def _log(self, state, **values):
        """Copy reviewed data once, then update only this attempt's outcome."""
        log = self.log_id
        if log:
            log._workflow().write(dict(values, state=state))
            return log
        snapshot = {key: self[key] for key in (
            "remote_id", "server_url", "login_fingerprint", "principal_type", "values_snapshot",
            "read_started_at", "automatic", "import_notes",
        )}
        lines = [fields.Command.create({
            "name": line.name, "expression": line.expression, "action": line.action,
            "source_plan_id": line.source_plan_id.id, "odoo_value": line.odoo_value,
            "cyclos_value": line.cyclos_value,
        }) for line in self.line_ids]
        log = self.env["cyclos.user.sync.entry"]._workflow().create(dict(
            snapshot, plan_id=self.plan_id.id, wallet_id=self.wallet_id.id,
            holder_id=self.holder_id.id, group_id=self.group_id.id, state=state,
            line_ids=lines, **values,
        ))
        self._workflow().log_id = log
        return log

    def _apply(self, durable=False):
        """Replay stored requests if the wallet still matches the built snapshot.

        A failed verification read leaves the outcome uncertain: Cyclos accepted
        every write, but may have silently ignored some fields. Neither success
        nor a mismatch can be established without reading them back.
        """
        self._lock()
        if self.log_id or self.state not in ("ready", "unchanged", "refused", "missing"):
            return
        wallet = self.wallet_id
        currency = self._lock_currency()
        if self._auto_disabled(currency) or self._import_blocked_by_auto(currency):
            return
        if not self._target_matches():
            self._mark_stale()
            return
        wallet._check_cyclos_wallet_write_access()
        if self.remote_group and not self.automatic:
            self._lock_wallet(wallet)
            if (wallet.cyclos_group_id != self.local_group_id or wallet.partner_id != self.holder_id
                    or wallet.cyclos_id != self.remote_id or not self._connection_matches(currency)):
                self._mark_stale()
                return
            if self.values_snapshot:
                comparison = wallet
                if self.group_id != self.local_group_id:
                    comparison = wallet.new({"cyclos_group_id": self.group_id.id}, origin=wallet)
                try:
                    matches = dump_cyclos_values(self._values_and_sources(comparison)[0]) == self.values_snapshot
                except UserError:
                    matches = False
                if not matches:
                    self._mark_stale()
                    return
            group = currency._cyclos_group(self.remote_group)
            if self.group_id != group:
                self._workflow().group_id = group
            if wallet.cyclos_group_id != group:
                wallet.cyclos_group_id = group
        if self.state in ("refused", "missing"):
            self._lock_wallet(wallet)
            if (wallet.partner_id != self.holder_id or wallet.cyclos_group_id != self.group_id
                    or wallet.cyclos_id != self.remote_id or not self._connection_matches(currency)
                    or self.values_snapshot and not self._lock_and_check_snapshot(wallet, currency)):
                self._mark_stale()
                return
            self._record_error(self.error, self.state)
            return
        if self.plan_id.direction == "import":
            return self._apply_import(wallet, currency)
        ## If a concurrent transaction updated the wallet or its server under
        ## this snapshot, fail before HTTP, not on the final bookkeeping write.
        sending_token = None
        if not self._lock_and_check_snapshot(wallet, currency):
            self._mark_stale()
            return
        ## Inline apply cannot commit: its transaction belongs to the caller.
        ## An interruption leaves the preview row ready; if Cyclos accepted a
        ## write, the user version or the POST precheck stops a second Apply.
        stored = self.requests or ()
        try:
            if any(r["method"] == "POST" for r in stored) and not self._address_creation_available():
                return
            for request in stored:
                if request["method"] == "PUT" and request["entrypoint"].startswith("/addresses/"):
                    if not self._address_configuration_matches(currency, request["entrypoint"]):
                        self._mark_stale()
                        return
        except (AccessError, DatabaseError):
            raise
        except Exception as error:
            self._record_error(error, self._error_state(error))
            return isinstance(error, UNREACHABLE)
        if stored:
            sending_token = uuid4().hex
            self._log("sending", sending_token=sending_token, requests=stored[:1])
            if durable:
                currency = self._commit_sending()
                if self.log_id.state != "sending" or self.log_id.sending_token != sending_token:
                    return
                if not self._lock_and_check_snapshot(wallet, currency):
                    self._mark_stale()
                    return
        for i, request in enumerate(stored):
            if i and request["method"] == "POST":
                try:
                    if not self._address_creation_available():
                        return
                except (AccessError, DatabaseError):
                    raise
                except Exception as error:
                    self._record_error(error, "partial")
                    return isinstance(error, UNREACHABLE)
            if i and request["method"] == "PUT" and request["entrypoint"].startswith("/addresses/"):
                try:
                    if not self._address_configuration_matches(currency, request["entrypoint"]):
                        self._mark_stale()
                        return
                except (AccessError, DatabaseError):
                    raise
                except Exception as error:
                    self._record_error(error, "partial")
                    return isinstance(error, UNREACHABLE)
            if i:
                self.log_id._workflow().requests = stored[:i + 1]
            try:
                currency._cyclos_rest_call(**request, timeout=CYCLOS_USER_SYNC_TIMEOUT)
            except (AccessError, DatabaseError):
                raise
            except Exception as error:
                state = self._error_state(error, user_request=request["entrypoint"].startswith("/users/"))
                if state == "conflict":
                    state = "refused"
                    error = UserError(_("Cyclos user changed since the preview."))
                if isinstance(error, requests.RequestException) and error.response is None:
                    state = "uncertain"
                elif self.accepted_count:
                    state = "partial"
                self._record_error(error, state)
                return isinstance(error, UNREACHABLE)
            self.log_id._workflow().accepted_count += 1
            if durable and i + 1 < len(stored):
                currency = self._commit_sending()
                if self.log_id.state != "sending" or self.log_id.sending_token != sending_token:
                    return
                if self._auto_disabled(currency) or not self._lock_and_check_snapshot(wallet, currency):
                    self._mark_stale()
                    return
        if stored:
            try:
                differences = self._verify_export_writes(wallet)
            except (AccessError, DatabaseError):
                raise
            except Exception as error:
                self._record_error(_("Could not verify the values written to Cyclos: %s")
                                   % self._error_text(error), "uncertain")
                return isinstance(error, UNREACHABLE)
            if differences:
                self._record_error("\n".join(differences), "mismatch")
                return
        wallet.write({
            "cyclos_user_values_sent": dump_cyclos_values({
                **json.loads(wallet.cyclos_user_values_sent or "{}"), **json.loads(self.values_snapshot),
            }),
            "cyclos_user_values_refused": False,
            "cyclos_user_sync_error": False,
        })
        if stored:
            self._log("applied")
            self._workflow().state = "applied"

    def _verify_export_writes(self, wallet):
        """Compare only written lines, using the actual payloads (notably numeric coordinates)."""
        sent_user, sent_address = {}, {}
        address_path = None
        for request in self._request_data():
            if request["entrypoint"].startswith("/users/"):
                sent_user = request["data"]
            else:
                sent_address = request["data"]
                if request["method"] == "PUT":
                    address_path = request["entrypoint"]
        data, _listing, address = wallet._cyclos_read_user_state(bool(sent_address), address_path)
        current = address[1]["address"] if address else {}
        kinds = wallet._cyclos_custom_kinds(data)
        differences = []
        for line in self.line_ids:
            if line.action == "keep":
                continue
            name = line.name
            sent = wallet._cyclos_remote_field(name, sent_user, sent_address)
            read = wallet._cyclos_remote_field(name, data["user"], current)
            change = wallet._cyclos_field_change(
                name, sent, read, equal=wallet._cyclos_canonical_equal(kinds.get(name), sent, read),
            )
            if change:
                differences.append(_("%(name)s: sent %(odoo_value)r, read %(cyclos_value)r") % change)
        return differences

    def _apply_import(self, wallet, currency):
        """Check every stored before-value, then write both records atomically."""
        self._lock_wallet(wallet)
        if (
            not self._target_matches()
            or wallet.partner_id != self.holder_id
            or wallet.cyclos_id != self.remote_id
            or wallet.cyclos_group_id != self.group_id
            or not self._connection_matches(currency)
            or self._would_erase_protected_fields(currency)
        ):
            self._mark_stale()
            return
        contact = wallet.partner_id
        records = {"wallet": wallet, "contact": contact}
        if any(change["target"] == "contact" for change in self.odoo_writes or ()):
            self.env.cr.execute(
                "SELECT id FROM res_partner WHERE id = %s FOR NO KEY UPDATE", [contact.id]
            )
            contact.invalidate_recordset()
        try:
            with self.env.cr.savepoint():
                updates = {"wallet": {}, "contact": {}}
                for change in self.odoo_writes or ():
                    role, name = change["target"], change["field"]
                    record = records[role]
                    field = record._fields.get(name)
                    Mapping = self.env["res.alt.currency.cyclos.user.field"]
                    if not Mapping._cyclos_import_safe_field(role, name, field) or (
                        role == "contact" and wallet._cyclos_import_propagation(name)
                    ):
                        self._mark_stale()
                        return
                    kind = field.type
                    current = wallet._cyclos_import_current(record, name)
                    if wallet._cyclos_import_equal(current, change["value"], kind):
                        continue
                    if not wallet._cyclos_import_equal(current, change["before"], kind):
                        self._mark_stale()
                        return
                    updates[role][name] = change["value"]
                written = [change for change in self.odoo_writes if change["field"] in updates[change["target"]]]
                if not written:
                    self._workflow().state = "unchanged"
                    return
                for role, values in updates.items():
                    if not values:
                        continue
                    payload = dict(values)
                    if role == "contact" and {
                        "street", "zip", "city", "state_id", "country_id",
                    } & payload.keys():
                        ## base_geolocalize clears both unless both are supplied.
                        for name in ("partner_latitude", "partner_longitude"):
                            if name not in payload:
                                payload[name] = wallet._cyclos_import_current(contact, name)
                    updates[role] = payload
                before = {role: self._import_guard_snapshot(record)
                          for role, record in records.items()}
                for role, payload in updates.items():
                    if payload:
                        records[role].write(payload)
                written_count = self._verify_import_writes(records, before, wallet)
                self._log("applied", written_count=written_count, odoo_writes=written)
                self._workflow().state = "applied"
        except (UserError, IntegrityError, DataError) as error:
            self._record_error(error, "refused")

    def _import_guard_snapshot(self, record):
        """Fingerprint stored columns, without reading protected field values into Odoo."""
        record.flush_recordset()
        names = [name for name, field in record._fields.items()
                 if field.store and not (field.compute or field.related or field.company_dependent)
                 and name not in ("write_date", "write_uid")]
        self.env.cr.execute(sql.SQL(
            "SELECT key, md5(CASE WHEN key IN ('partner_latitude', 'partner_longitude') "
            "THEN COALESCE(NULLIF(value::text, 'null')::double precision, 0)::text "
            "ELSE value::text END) FROM {} AS row "
            "CROSS JOIN LATERAL jsonb_each(to_jsonb(row)) "
            "WHERE row.id = %s AND key = ANY(%s)"
        ).format(sql.Identifier(record._table)), [record.id, names])
        result = dict(self.env.cr.fetchall())
        for name in names:
            field = record._fields[name]
            if field.type != "many2many":
                continue
            self.env.cr.execute(sql.SQL(
                "SELECT md5(COALESCE(string_agg({col}::text, ',' ORDER BY {col}), '')) "
                "FROM {table} WHERE {owner} = %s"
            ).format(col=sql.Identifier(field.column2), table=sql.Identifier(field.relation),
                     owner=sql.Identifier(field.column1)), [record.id])
            result[name] = self.env.cr.fetchone()[0]
        return result

    def _verify_import_writes(self, records, before, wallet):
        """Refuse the entire savepoint if Odoo stored an unplanned change."""
        after = {role: self._import_guard_snapshot(record) for role, record in records.items()}
        planned = {"wallet": set(), "contact": set()}
        unexpected = []
        for change in self.odoo_writes or ():
            role, name = change["target"], change["field"]
            planned[role].add(name)
            record = records[role]
            record.invalidate_recordset([name])
            value = wallet._cyclos_import_current(record, name)
            if not wallet._cyclos_import_equal(value, change["value"], record._fields[name].type):
                unexpected.append(f"{role}.{name}")
        for role, values in after.items():
            for name in (values.keys() | before[role].keys()) - planned[role]:
                if values.get(name) != before[role].get(name):
                    unexpected.append(f"{role}.{name}")
        if unexpected:
            raise UserError(_("Odoo changed fields that did not match the import plan: %s")
                            % ", ".join(sorted(unexpected)))
        return sum(before[role].get(name) != after[role].get(name)
                   for role, names in planned.items() for name in names)

    def _commit_sending(self):
        """Save the send marker or accepted prefix and reacquire the locks."""
        self.env.cr.commit()
        self._lock()
        self.log_id.invalidate_recordset()
        return self._lock_currency()

    def _address_creation_available(self):
        """Recheck an unversioned address POST without issuing any write."""
        listing = self.wallet_id._cyclos_address_listing()
        if listing.get("addresses") or not listing.get("canCreate"):
            self._mark_stale()
            return False
        return True

    def _address_configuration_matches(self, currency, path):
        """Check that replay will not strip newly disabled address fields."""
        data = json.loads(currency._cyclos_rest_call(
            "GET", path + "/data-for-edit", timeout=CYCLOS_USER_SYNC_TIMEOUT,
        ).text)
        return isinstance(self.address_enabled_fields, list) and (
            set(data["enabledFields"]) == set(self.address_enabled_fields)
        )

    def _lock_wallet(self, wallet):
        """Lock the destination wallet and read fresh field values."""
        self.env.cr.execute(
            "SELECT id FROM res_partner_backend WHERE id = %s FOR NO KEY UPDATE",
            [wallet.id],
        )
        wallet.invalidate_recordset()

    def _would_erase_protected_fields(self, currency):
        """Check all planned erasures, even lines hidden from the caller."""
        plan = self.plan_id.sudo()
        if not self.automatic:
            return plan.never_empty and "empty" in self.sudo().line_ids.mapped("action")
        sources = self.wallet_id._cyclos_desired_values()[1]
        return any(line.action == "empty" and sources.get(line.name, plan).never_empty
                   for line in self.sudo().line_ids)

    def _values_and_sources(self, wallet):
        if self.automatic:
            return wallet._cyclos_desired_values()
        plan = self.plan_id.sudo()
        values = plan.mapping_id._cyclos_user_values(wallet.sudo(), set())
        return values, {name: plan for name in values}

    def _lock_and_check_snapshot(self, wallet, currency):
        """Lock the wallet and check that all snapshot inputs still match."""
        self._lock_wallet(wallet)
        try:
            values, _sources = self._values_and_sources(wallet)
        except UserError:
            return False
        return not (
            not self._target_matches()
            or (self.automatic and not self.plan_id.automatic)
            or dump_cyclos_values(values) != self.values_snapshot
            or wallet.cyclos_id != self.remote_id
            or wallet.partner_id != self.holder_id
            or wallet.cyclos_group_id != self.group_id
            or not self._connection_matches(currency)
            or self._would_erase_protected_fields(currency)
        )

    def _error_state(self, error, user_request=False):
        """Classify a stale version, data refusal, or retryable failure."""
        if isinstance(error.__cause__, requests.HTTPError):
            error = error.__cause__
        if isinstance(error, requests.HTTPError) and error.response is not None:
            status = error.response.status_code
            if status == 404 and user_request and "/addresses" not in (error.response.url or ""):
                return "missing"
            if status == 409:
                try:
                    body = error.response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict) and body.get("code") == "staleEntity":
                    return "conflict"
            if status in (400, 403, 409, 422):
                return "refused"
        if isinstance(error, (UserError, ValueError)):
            return "refused"
        return "failed"

    @staticmethod
    def _error_text(error):
        """Return the message of ``error``, without the Cyclos answer that a
        refusal carries as its second argument."""
        if (isinstance(error, ValueError) and len(error.args) == 2
                and isinstance(error.args[1], requests.Response)):
            return str(error.args[0])
        return str(error)

    def _record_error(self, error, state, vals=None):
        """Preview errors are private until Apply; only attempts update wallet markers."""
        building = self.state == "pending"
        if state == "conflict":
            state = "refused"
            error = _("Cyclos user changed since the preview.")
        error = self._error_text(error)
        values = dict(vals or {}, state=state, error=error)
        if building and self.wallet_id and not values.get("remote_id"):
            wallet = self.wallet_id
            currency = wallet.alt_currency_id
            values.update(remote_id=wallet.cyclos_id, server_url=currency.cyclos_server_url,
                          login_fingerprint=self._login_fingerprint(currency),
                          principal_type=currency.cyclos_server_principal_type)
            if self.automatic:
                values["values_snapshot"] = wallet.cyclos_user_values
        self._workflow().write(values)
        if building:
            return
        log = self._log(state, error=error)
        if self.plan_id.direction == "import":
            return
        wallet = self.wallet_id
        refused = wallet.cyclos_user_values_refused
        if state in ("refused", "mismatch"):
            if self.values_snapshot:
                refused = self.values_snapshot
        wallet._cyclos_record_sync_error(error, refused)
        log._invalidate_sent_values()


class CyclosSyncField(models.AbstractModel):
    """A mapped field difference, with the old value retained for undo."""

    _name = "cyclos.sync.field"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos User Synchronization Field Change"

    source_plan_id = fields.Many2one("cyclos.user.sync", ondelete="set null",
                                     help="Plan whose mapping supplied this field's value.")
    name = fields.Char("Cyclos field", required=True, help="Cyclos field compared on this line.")
    expression = fields.Char(
        "Odoo expression",
        help="Mapping expression used for export or Odoo field targeted for import when this attempt was built.",
    )
    cyclos_value = fields.Text("Cyclos value", help="Value read from Cyclos when this attempt was built.")
    odoo_value = fields.Text("Odoo value", help="Value read or calculated in Odoo when this attempt was built.")
    action = fields.Selection(
        [
            ("fill", "Fill"), ("replace", "Replace"), ("empty", "Empty"), ("keep", "Keep"),
        ],
        required=True,
        help="What the plan proposes for the value in the receiving system: fill, replace, empty or keep it.",
    )
    _workflow_defaults = dict(expression=False, cyclos_value=False, odoo_value=False)


class CyclosUserSyncLine(models.Model):
    _name = "cyclos.user.sync.line"
    _inherit = "cyclos.sync.field"
    _description = "Cyclos User Synchronization Field Change"
    entry_id = fields.Many2one("cyclos.user.sync.entry", required=True, index=True, ondelete="cascade")
    holder_id = fields.Many2one(related="entry_id.holder_id", store=True)
    group_id = fields.Many2one(related="entry_id.group_id", store=True)
    plan_id = fields.Many2one(related="entry_id.plan_id", store=True, index=True)
    entry_state = fields.Selection(string="Entry state", related="entry_id.state", store=True)


class CyclosUserSyncPreviewLine(models.TransientModel):
    _name = "cyclos.user.sync.preview.line"
    _inherit = "cyclos.sync.field"
    _description = "Cyclos field preview"
    _transient_max_hours = 48
    entry_id = fields.Many2one("cyclos.user.sync.preview.wallet", required=True, index=True, ondelete="cascade")
    holder_id = fields.Many2one(related="entry_id.holder_id")
    group_id = fields.Many2one(related="entry_id.group_id")
    preview_id = fields.Many2one(related="entry_id.preview_id", store=True, index=True, ondelete="cascade")
