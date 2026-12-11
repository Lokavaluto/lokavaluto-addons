import json
import threading
from datetime import timezone
from hashlib import sha256
from uuid import uuid4

import requests
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.osv import expression
from odoo.sql_db import db_connect
from psycopg2 import Error as DatabaseError

from .wallet import CYCLOS_USER_SYNC_CRON, CYCLOS_USER_SYNC_TIMEOUT


## Only server-side workflow methods may supply this capability. RPC callers
## cannot set state, inject requests, or rewrite an applied entry's undo data.
_WORKFLOW = object()
FROZEN_STATES = ("partial", "uncertain", "sending")
ACTIVE_AUTOMATIC_STATES = ("pending", "ready", "queued", "sending")
UNREACHABLE = (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
QUEUE_LOCK = 780261510241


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
        self._check_workflow()
        return super().unlink()


class CyclosUserSync(models.Model):
    """A manual preview or automatic batch for one currency."""

    _name = "cyclos.user.sync"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos User Synchronization Plan"

    currency_id = fields.Many2one(
        "res.alt.currency", required=True, index=True, ondelete="restrict"
    )
    origin = fields.Selection(
        [("manual", "Manual"), ("automatic", "Automatic")], required=True
    )
    _workflow_defaults = dict(origin="manual", entry_ids=[])
    entry_ids = fields.One2many("cyclos.user.sync.entry", "plan_id", string="Entries")
    total_count = fields.Integer("Total entries", compute="_compute_progress")
    built_count = fields.Integer("Built entries", compute="_compute_progress")
    applied_count = fields.Integer("Applied entries", compute="_compute_progress")

    @api.depends("entry_ids.state")
    def _compute_progress(self):
        """Count attempted builds and successful applications, including no-ops."""
        for plan in self:
            states = plan.entry_ids.mapped("state")
            plan.total_count = len(states)
            plan.built_count = len(states) - states.count("pending")
            plan.applied_count = states.count("applied")

    @api.model
    def _new_plan(self, currency, wallets, origin):
        """Store pending entries for the selected wallets and return their plan."""
        return self._workflow().create(
            {
                "currency_id": currency.id,
                "origin": origin,
                "entry_ids": [
                    fields.Command.create({"wallet_id": wallet.id, "state": "pending"})
                    for wallet in wallets
                ],
            }
        )

    @api.model
    def _preview(self, currency, wallets, single=False):
        """Build or queue a manual plan and return its creation notification."""
        wallets._check_cyclos_wallet_write_access()
        if any(wallet.type != "cyclos" or not wallet.cyclos_id for wallet in wallets):
            raise UserError(_("Only existing Cyclos users can be synchronized."))
        total = len(wallets)
        wallets = wallets.filtered_domain(currency._cyclos_sync_scope())
        if single and not wallets:
            raise UserError(_("This wallet is outside the Cyclos synchronization scope."))
        if wallets:
            plan = self._new_plan(currency, wallets, "manual")
            if len(wallets) == 1:
                plan.entry_ids._build()
            else:
                self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Cyclos user synchronization"),
                "message": (
                    _("Synchronization plan created for %(count)s of %(total)s user(s).")
                    % {"count": len(wallets), "total": total}
                    if wallets else _("No existing Cyclos wallet matches the scope.")
                ),
                "type": "success" if wallets else "warning",
            },
        }

    def _checked_action(self):
        """Require the original wallet or currency permissions before acting.

        Lock the entries as cron does so deletion cannot race a remote write.
        """
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        ## Read complete membership only to make the permission check stricter.
        complete = self.sudo().entry_ids
        wallet_ids = set(entry.wallet_id.id for entry in complete)
        single = len(wallet_ids) == 1 and False not in wallet_ids
        if single:
            self.env["res.partner.backend"].browse(list(wallet_ids))._check_cyclos_wallet_write_access()
        else:
            self.currency_id.check_access_rights("write")
            self.currency_id.check_access_rule("write")
        entries = self.env["cyclos.user.sync.entry"].search([("plan_id", "=", self.id)])
        if len(entries) != len(complete):
            raise AccessError(_("You cannot access every entry of this synchronization plan."))
        for entry in entries.sorted("id"):
            entry._lock()
        self.env.cr.execute(
            "SELECT id FROM cyclos_user_sync WHERE id = %s FOR UPDATE", [self.id]
        )
        return single

    def action_apply(self):
        """Apply the built entries; cron sends a multi-wallet plan."""
        single = self._checked_action()
        if any(entry.state == "pending" for entry in self.entry_ids):
            raise UserError(_(
                "Wait for the synchronization plan to finish building before "
                "applying it."
            ))
        ready = self.entry_ids.filtered(lambda entry: entry.state == "ready")
        if single:
            for entry in ready:
                entry._apply()
        elif ready:
            ready._workflow().write({"state": "queued"})
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()
        return True

    def action_rebuild(self):
        """Read fresh values for entries that were not applied."""
        single = self._checked_action()
        if any(entry.state in ("queued", "sending") for entry in self.entry_ids):
            raise UserError(_(
                "Wait for the synchronization plan to finish applying before "
                "rebuilding it."
            ))
        latest = {}
        for entry in self.entry_ids.sorted("id"):
            if entry.wallet_id:
                latest[entry.wallet_id.id] = entry
        entries = self.env["cyclos.user.sync.entry"]
        for wallet_id, entry in latest.items():
            if self.origin == "automatic" and entries.search_count([
                ("plan_id.origin", "=", "automatic"),
                ("state", "in", ACTIVE_AUTOMATIC_STATES),
                ("wallet_id", "=", wallet_id), ("id", "!=", entry.id),
            ], limit=1):
                continue
            if entry._is_frozen():
                entry = entries._workflow().create({
                    "plan_id": self.id, "wallet_id": wallet_id, "state": "pending",
                })
            else:
                entry._workflow().state = "pending"
            entries |= entry
        if single:
            for entry in entries:
                entry._build()
        elif entries:
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()
        return True

    def action_delete(self):
        """Delete an unapplied plan, preserving all plans that hold undo data."""
        self._checked_action()
        if any(entry._is_frozen() for entry in self.entry_ids):
            raise UserError(_("An applied synchronization plan cannot be deleted."))
        return self._workflow().unlink()

    @api.model
    def _process_queue(self, batch):
        """Hold a separate transaction open across all work-cursor commits."""
        ## Use a real lock cursor even under Odoo's TestCursor. Unit tests can
        ## contend for it, but TestCursor.commit() does not commit the work.
        with db_connect(self.env.cr.dbname).cursor() as lock_cr:
            lock_cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [QUEUE_LOCK])
            if lock_cr.fetchone()[0]:
                self._run_queue(batch)

    def _run_queue(self, batch):
        """Process a bounded batch, reusing failed automatic entries.

        Commit completed work per wallet. Save automatic builds before sending
        so a worker interruption cannot discard a request already sent.
        """
        Entry = self.env["cyclos.user.sync.entry"]
        Wallet = self.env["res.partner.backend"]
        interrupted = Entry.search([("state", "=", "sending")])
        interrupted._workflow().write({
            "state": "uncertain", "error": _("Sending was interrupted before the outcome was recorded."),
            "uncertain_at": self._queue_event_time(),
        })
        manual = [("plan_id.origin", "=", "manual"), ("state", "in", ("pending", "queued"))]
        automatic_pending = [
            ("plan_id.origin", "=", "automatic"),
            ("plan_id.currency_id.cyclos_user_sync_auto", "=", True),
            ("state", "in", ("pending", "ready", "queued")),
        ]
        pending = expression.OR([manual, automatic_pending])
        entries = Entry.search(pending, limit=batch)
        reserved = Entry.search([
            ("plan_id.origin", "=", "automatic"),
            ("state", "in", ACTIVE_AUTOMATIC_STATES),
        ]).wallet_id
        enabled = self.env["res.alt.currency"].search([("cyclos_user_sync_auto", "=", True)])
        due = expression.AND([
            [("cyclos_user_sync_needed", "=", True),
             ("id", "not in", (reserved | interrupted.wallet_id).ids)],
            expression.OR([currency._cyclos_sync_scope() for currency in enabled]),
        ])
        capacity = batch - len(entries)
        if capacity:
            attempts = Entry.search([
                ("wallet_id.cyclos_user_sync_needed", "=", True),
                "|", ("plan_id.origin", "=", "automatic"), ("state", "=", "applied"),
            ], order="write_date desc, id desc")
            latest = {}
            for entry in attempts:
                if entry.wallet_id:
                    latest.setdefault(entry.wallet_id.id, entry)
            blocked = self._blocked_uncertain_wallets(attempts)
            due += [("id", "not in", blocked)]
            latest = {
                wid: entry for wid, entry in latest.items()
                if entry.plan_id.origin == "automatic"
                and entry.state in ("failed", "stale", "partial")
            }
            wallets = Wallet.search(
                due + [("id", "not in", list(latest))], order="id", limit=capacity
            )
            if len(wallets) < capacity:
                eligible = set(Wallet.search(due + [("id", "in", list(latest))]).ids)
                selected = [wid for wid in reversed(latest) if wid in eligible]
                for wallet_id in selected[:capacity - len(wallets)]:
                    entry = latest[wallet_id]
                    if entry._is_frozen() or entry.wallet_id.alt_currency_id != entry.plan_id.currency_id:
                        wallets |= entry.wallet_id
                    else:
                        entry._workflow().state = "pending"
                        entries |= entry
            for currency in wallets.alt_currency_id:
                group = wallets.filtered(lambda w: w.alt_currency_id == currency)
                entries |= self._new_plan(currency, group, "automatic").entry_ids
        unreachable = set()
        failures = set()
        testing = getattr(threading.current_thread(), "testing", False)
        for entry in entries:
            automatic = entry.plan_id.origin == "automatic"
            currency_id = entry.plan_id.currency_id.id
            if currency_id not in unreachable:
                offline = entry._build() if entry.state == "pending" else False
                if entry.state == "queued" or (entry.state == "ready" and automatic):
                    offline = entry._apply(durable=not testing)
                if offline:
                    unreachable.add(currency_id)
            if entry.state in ("failed", "stale", "partial", "uncertain"):
                failures.add(currency_id)
            if (
                automatic and entry.state == "applied"
                and not (entry.line_ids or entry.requests)
            ):
                plan = entry.plan_id
                entry._workflow().unlink()
                if not plan.entry_ids:
                    plan._workflow().unlink()
            if not testing:
                self.env.cr.commit()
        remaining = [("plan_id.currency_id", "not in", list(unreachable))]
        if Entry.search_count(pending + remaining) or Wallet.search_count(
            due + [("alt_currency_id", "not in", list(unreachable | failures))]
        ):
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()

    def _queue_event_time(self):
        """Use database wall time, not the transaction start or worker clock."""
        self.env.cr.execute("SELECT EXTRACT(epoch FROM clock_timestamp())::double precision")
        return self.env.cr.fetchone()[0]

    @staticmethod
    def _blocked_uncertain_wallets(attempts):
        """Only a later fresh, applied export resolves an uncertain export."""
        uncertain, applied = {}, {}
        for entry in attempts:
            wid = entry.wallet_id.id
            if entry.state == "uncertain" and entry.plan_id.origin == "automatic":
                when = entry.uncertain_at or entry.write_date.replace(tzinfo=timezone.utc).timestamp()
                uncertain[wid] = max(uncertain.get(wid, 0), when)
            elif entry.state == "applied":
                applied[wid] = max(applied.get(wid, 0), entry.read_started_at)
        return [wid for wid, when in uncertain.items() if applied.get(wid, 0) <= when]


class CyclosUserSyncEntry(models.Model):
    """The snapshot and ordered requests for one existing Cyclos wallet."""

    _name = "cyclos.user.sync.entry"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos User Synchronization Entry"

    plan_id = fields.Many2one(
        "cyclos.user.sync", required=True, index=True, ondelete="cascade"
    )
    wallet_id = fields.Many2one(
        "res.partner.backend", string="Wallet", index=True, ondelete="set null"
    )
    holder_id = fields.Many2one("res.partner", string="Holder")
    group_id = fields.Many2one("cyclos.group", string="Cyclos group")
    state = fields.Selection(
        [
            ("pending", "Pending build"),
            ("ready", "Ready"),
            ("queued", "Queued for application"),
            ("sending", "Sending"),
            ("applied", "Applied"),
            ("refused", "Refused"),
            ("stale", "Stale"),
            ("failed", "Failed"),
            ("partial", "Partially applied"),
            ("uncertain", "Outcome uncertain"),
        ],
        default="pending",
        required=True,
        index=True,
    )
    values_snapshot = fields.Text("Computed values at build time")
    remote_id = fields.Char("Cyclos user ID")
    server_url = fields.Char("Cyclos server at build time")
    login_fingerprint = fields.Char("Cyclos login fingerprint at build time")
    principal_type = fields.Char("Cyclos login type at build time")
    accepted_count = fields.Integer("Accepted requests")
    requests = fields.Json("Stored requests")
    address_enabled_fields = fields.Json("Cyclos address fields at build time")
    sending_token = fields.Char("Current Cyclos send marker")
    read_started_at = fields.Float("Cyclos read time for this plan entry")
    uncertain_at = fields.Float("Time the Cyclos outcome became uncertain")
    error = fields.Text("Error")
    line_ids = fields.One2many(
        "cyclos.user.sync.line", "entry_id", string="Field changes"
    )
    _workflow_defaults = dict(
        state="pending", wallet_id=False, holder_id=False, group_id=False,
        values_snapshot=False, remote_id=False, server_url=False, login_fingerprint=False,
        principal_type=False, accepted_count=0, requests=False, address_enabled_fields=False,
        sending_token=False, read_started_at=0, uncertain_at=0,
        error=False, line_ids=[],
    )

    def _lock(self):
        """Serialize changes to this entry and discard cached pre-lock state."""
        self.ensure_one()
        self.env.cr.execute(
            "SELECT id FROM cyclos_user_sync_entry WHERE id = %s FOR UPDATE", [self.id]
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
        return self.plan_id.origin == "automatic" and not currency.cyclos_user_sync_auto

    def _is_frozen(self):
        """Whether changing this attempt could destroy remote-write evidence."""
        return self.state in FROZEN_STATES or bool(self.accepted_count) or (
            self.state == "applied" and bool(self.requests)
        )

    @staticmethod
    def _login_fingerprint(currency):
        """Compare logins without exposing the restricted login on plan records."""
        return sha256((currency.sudo().cyclos_server_login or "").encode()).hexdigest()

    def _request_data(self):
        """Return the immutable stored requests with decoded JSON for inspection."""
        self.ensure_one()
        return [
            dict(method=r["method"], entrypoint=r["entrypoint"], data=json.loads(r["body"]))
            if "body" in r else r for r in self.requests or ()
        ]

    def _target_matches(self):
        """Return whether the entry still points to a Cyclos user on its currency."""
        wallet = self.wallet_id
        return bool(
            wallet.type == "cyclos" and wallet.cyclos_id
            and wallet.alt_currency_id == self.plan_id.currency_id
            and wallet.filtered_domain(self.plan_id.currency_id._cyclos_sync_scope())
        )

    def _mark_stale(self):
        """Record that the local wallet no longer matches the plan."""
        self._workflow().write(
            {
                "state": "partial" if self.accepted_count else "stale",
                "error": _("The Cyclos wallet has changed."),
            }
        )

    def _build(self):
        """Read fresh Cyclos data for a pending entry without sending changes."""
        self._lock()
        if self.state != "pending":
            return
        currency = self._lock_currency()
        if self._auto_disabled(currency):
            return
        wallet = self.wallet_id
        if not self._target_matches():
            self._mark_stale()
            return
        wallet._check_cyclos_wallet_write_access()
        line_commands = [fields.Command.clear()]
        vals: dict[str, object] = {"line_ids": line_commands, "requests": [], "error": False}
        vals["read_started_at"] = self.plan_id._queue_event_time()
        try:
            with self.env.cr.savepoint():
                wallet._cyclos_read_group(timeout=CYCLOS_USER_SYNC_TIMEOUT)
        except (AccessError, DatabaseError):
            raise
        except Exception as error:
            self._record_error(error, "failed", vals)
            return isinstance(error, UNREACHABLE)
        if not self._target_matches():
            self._mark_stale()
            return
        snapshot = wallet.cyclos_user_values
        vals.update(
            values_snapshot=snapshot,
            remote_id=wallet.cyclos_id,
            server_url=wallet.alt_currency_id.cyclos_server_url,
            login_fingerprint=self._login_fingerprint(currency),
            principal_type=currency.cyclos_server_principal_type,
            holder_id=wallet.partner_id.id,
            group_id=wallet.cyclos_group_id.id,
        )
        try:
            if wallet.cyclos_user_values_error:
                raise UserError(wallet.cyclos_user_values_error)
            lines, planned_requests, enabled_fields = wallet._cyclos_prepare_user_fields(
                json.loads(snapshot)
            )
            vals["address_enabled_fields"] = enabled_fields
        except (AccessError, DatabaseError):
            raise
        except Exception as error:
            self._record_error(error, self._error_state(error), vals)
            return isinstance(error, UNREACHABLE)
        line_commands.extend(fields.Command.create(line) for line in lines)
        stored = [
            dict(method=r["method"], entrypoint=r["entrypoint"], body=json.dumps(r["data"]))
            for r in planned_requests
        ]
        self._workflow().write(dict(vals, requests=stored, state="ready"))

    def _apply(self, durable=False):
        """Replay stored requests if the wallet still matches the built snapshot."""
        self._lock()
        if self.state not in ("queued", "ready"):
            return
        wallet = self.wallet_id
        currency = self._lock_currency()
        if self._auto_disabled(currency):
            return
        if not self._target_matches():
            self._mark_stale()
            return
        wallet._check_cyclos_wallet_write_access()
        ## If a concurrent transaction updated the wallet or its server under
        ## this snapshot, fail before HTTP, not on the final bookkeeping write.
        original_state = self.state
        sending_token = None
        if self.requests and durable:
            sending_token = uuid4().hex
            self._workflow().write({"state": "sending", "sending_token": sending_token})
            currency = self._commit_sending()
            if self.state != "sending" or self.sending_token != sending_token:
                return
            if self._auto_disabled(currency):
                self._workflow().state = original_state
                return
        if not self._lock_and_check_snapshot(wallet, currency):
            self._mark_stale()
            return
        ## Inline apply cannot commit: its transaction belongs to the caller.
        ## An interruption leaves it ready; versions and the POST precheck
        ## make a subsequent replay stale if Cyclos accepted the write.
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
            try:
                currency._cyclos_rest_call(**request, timeout=CYCLOS_USER_SYNC_TIMEOUT)
            except (AccessError, DatabaseError):
                raise
            except Exception as error:
                state = self._error_state(error)
                if isinstance(error, requests.RequestException) and error.response is None:
                    state = "uncertain"
                elif self.accepted_count:
                    state = "partial"
                self._record_error(error, state)
                return isinstance(error, UNREACHABLE)
            self._workflow().accepted_count += 1
            if durable and i + 1 < len(stored):
                currency = self._commit_sending()
                if self.state != "sending" or self.sending_token != sending_token:
                    return
                if self._auto_disabled(currency) or not self._lock_and_check_snapshot(wallet, currency):
                    self._mark_stale()
                    return
        wallet.write({
            "cyclos_user_values_sent": self.values_snapshot,
            "cyclos_user_values_refused": False,
            "cyclos_user_sync_error": False,
        })
        self._workflow().write({"state": "applied"})

    def _commit_sending(self):
        """Save the send marker or accepted prefix and reacquire the locks."""
        self.env.cr.commit()
        self._lock()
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
        return (currency.cyclos_user_sync_never_empty
                and "empty" in self.sudo().line_ids.mapped("action"))

    def _lock_and_check_snapshot(self, wallet, currency):
        """Lock the wallet and check that all snapshot inputs still match."""
        self._lock_wallet(wallet)
        return not (
            not self._target_matches()
            or wallet.cyclos_user_values != self.values_snapshot
            or wallet.cyclos_id != self.remote_id
            or wallet.partner_id != self.holder_id
            or wallet.cyclos_group_id != self.group_id
            or not self._connection_matches(currency)
            or self._would_erase_protected_fields(currency)
        )

    def _connection_matches(self, currency):
        """Compare the server and authentication identity for this export."""
        return (currency.cyclos_server_url == self.server_url
                and self.login_fingerprint == self._login_fingerprint(currency)
                and self.principal_type == currency.cyclos_server_principal_type)

    @staticmethod
    def _error_state(error):
        """Classify a stale version, data refusal, or retryable failure."""
        if isinstance(error.__cause__, requests.HTTPError):
            error = error.__cause__
        if isinstance(error, requests.HTTPError) and error.response is not None:
            status = error.response.status_code
            if status == 409:
                try:
                    body = error.response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict) and body.get("code") == "staleEntity":
                    return "stale"
            if status in (400, 403, 409, 422):
                return "refused"
        if isinstance(error, (UserError, ValueError)):
            return "refused"
        return "failed"

    def _record_error(self, error, state, vals=None):
        """Keep the failure on the entry and update the wallet's retry markers."""
        values = dict(vals or {}, state=state, error=str(error))
        if state == "uncertain":
            values["uncertain_at"] = self.plan_id._queue_event_time()
        self._workflow().write(values)
        wallet = self.wallet_id
        refused = (
            self.values_snapshot
            if state == "refused"
            else wallet.cyclos_user_values_refused
        )
        wallet._cyclos_record_sync_error(error, refused)


class CyclosUserSyncLine(models.Model):
    """A mapped field difference, with the old value retained for undo."""

    _name = "cyclos.user.sync.line"
    _inherit = "cyclos.sync.workflow"
    _description = "Cyclos User Synchronization Field Change"

    entry_id = fields.Many2one(
        "cyclos.user.sync.entry", required=True, index=True, ondelete="cascade"
    )
    name = fields.Char("Cyclos field", required=True)
    cyclos_value = fields.Text("Cyclos value")
    odoo_value = fields.Text("Odoo value")
    action = fields.Selection(
        [
            ("fill", "Fill"), ("replace", "Replace"), ("empty", "Empty"), ("keep", "Keep"),
        ],
        required=True,
    )
    _workflow_defaults = dict(cyclos_value=False, odoo_value=False)
