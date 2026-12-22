import logging
from datetime import timedelta, timezone

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


_logger = logging.getLogger(__name__)
RETENTION_BATCH = 200
RATE_DAYS = 30
## Measured on a small journal sample, excluding indexes and chatter.
ENTRY_BYTES = 1300
LINE_BYTES = 120
BYTES_PER_MB = 1000000


class CyclosSyncRetention(models.Model):
    _inherit = "res.alt.currency"

    cyclos_sync_retention_days = fields.Integer(
        "Retention days", groups="base.group_system",
        help="Delete eligible attempts older than this many days, including resolved undo data. Zero means no age limit.",
    )
    cyclos_sync_retention_line_limit = fields.Integer(
        "Maximum field lines", groups="base.group_system",
        help="Delete the oldest eligible attempts to meet this limit. Undo data and entries still needed for synchronization are protected. Zero means no limit.",
    )
    cyclos_sync_retention_entries = fields.Integer(
        "Journal entries", compute="_compute_cyclos_sync_retention", groups="base.group_system",
        help="Current number of wallet attempts in this currency's synchronization journal.",
    )
    cyclos_sync_retention_lines = fields.Integer(
        "Journal field lines", compute="_compute_cyclos_sync_retention", groups="base.group_system",
        help="Current number of field comparisons retained in this currency's journal.",
    )
    cyclos_sync_retention_oldest = fields.Datetime(
        "Oldest journal entry", compute="_compute_cyclos_sync_retention", groups="base.group_system",
        help="Creation date of the oldest retained attempt.",
    )
    cyclos_sync_retention_size_mb = fields.Float(
        "Estimated journal size (MB)", digits=(16, 3), compute="_compute_cyclos_sync_retention",
        groups="base.group_system", help="Approximate size of the entries and field lines, excluding indexes and chatter.",
    )
    cyclos_sync_retention_lines_per_day = fields.Float(
        "Field lines per day", digits=(16, 2), compute="_compute_cyclos_sync_retention", groups="base.group_system",
        help="Daily average for the retained entries created over the last 30 days.",
    )
    cyclos_sync_retention_projected_mb = fields.Float(
        "Projected journal size (MB)", digits=(16, 3), compute="_compute_cyclos_sync_retention", groups="base.group_system",
        help="Estimate using the recent rate and the tighter configured limit. Protected entries can make the actual size larger.",
    )

    cyclos_sync_journal_count = fields.Integer(
        "Cyclos journal", compute="_compute_cyclos_sync_journal_count",
        groups="lcc_lokavaluto_app_connection.group_wallet_accounts_manager,base.group_system",
    )

    @api.depends_context("uid")
    @api.depends("cyclos_sync_plan_ids.entry_ids")
    def _compute_cyclos_sync_journal_count(self):
        """Count visible attempts, not the administrator's retention total."""
        Entry = self.env["cyclos.user.sync.entry"]
        for currency in self:
            currency.cyclos_sync_journal_count = Entry.search_count([
                ("plan_id.currency_id", "=", currency._origin.id),
            ])

    def action_cyclos_sync_journal(self):
        """Open the attempts of the plans of this currency, newest first."""
        self.ensure_one()
        action = self.env["ir.actions.actions"]._for_xml_id("lcc_cyclos_base.action_cyclos_user_sync_entry")
        name = _("Synchronization journal of %s") % self.display_name
        action.update(name=name, display_name=name, domain=[("plan_id.currency_id", "=", self.id)])
        return action

    @api.constrains("cyclos_sync_retention_days", "cyclos_sync_retention_line_limit")
    def _check_cyclos_sync_retention(self):
        if any(c.cyclos_sync_retention_days < 0 or c.cyclos_sync_retention_line_limit < 0 for c in self):
            raise ValidationError(_("Journal retention limits cannot be negative."))

    @api.depends("cyclos_sync_retention_days", "cyclos_sync_retention_line_limit",
                 "cyclos_sync_plan_ids.entry_ids.line_ids")
    def _compute_cyclos_sync_retention(self):
        since = fields.Datetime.now() - timedelta(days=RATE_DAYS)
        self.env["cyclos.user.sync.entry"].flush_model(["plan_id", "create_date"])
        self.env["cyclos.user.sync.line"].flush_model(["entry_id"])
        self.env["cyclos.user.sync"].flush_model(["currency_id"])
        self.env.cr.execute("""
            SELECT p.currency_id, count(DISTINCT e.id), count(l.id), min(e.create_date),
                   count(DISTINCT e.id) FILTER (WHERE e.create_date >= %s),
                   count(l.id) FILTER (WHERE e.create_date >= %s)
              FROM cyclos_user_sync p
              JOIN cyclos_user_sync_entry e ON e.plan_id = p.id
              LEFT JOIN cyclos_user_sync_line l ON l.entry_id = e.id
             WHERE p.currency_id = ANY(%s) GROUP BY p.currency_id
        """, (since, since, self._origin.ids))
        stats = {cid: (entries, lines, oldest, recent_entries, recent_lines)
                 for cid, entries, lines, oldest, recent_entries, recent_lines in self.env.cr.fetchall()}
        for currency in self:
            entries, lines, oldest, recent_entries, recent_lines = stats.get(currency._origin.id, (0, 0, False, 0, 0))
            total_bytes = entries * ENTRY_BYTES + lines * LINE_BYTES
            rates = []
            if currency.cyclos_sync_retention_days:
                rates.append((recent_entries * ENTRY_BYTES + recent_lines * LINE_BYTES)
                             * currency.cyclos_sync_retention_days / RATE_DAYS)
            if currency.cyclos_sync_retention_line_limit and lines:
                rates.append(total_bytes * currency.cyclos_sync_retention_line_limit / lines)
            currency.cyclos_sync_retention_entries = entries
            currency.cyclos_sync_retention_lines = lines
            currency.cyclos_sync_retention_oldest = oldest
            currency.cyclos_sync_retention_size_mb = total_bytes / BYTES_PER_MB
            currency.cyclos_sync_retention_lines_per_day = recent_lines / RATE_DAYS
            currency.cyclos_sync_retention_projected_mb = min(rates, default=total_bytes) / BYTES_PER_MB

    @api.model
    def _cron_cyclos_sync_retention(self, batch_size=RETENTION_BATCH):
        """Never prune evidence while the runner or an inline Apply is using it."""
        if batch_size <= 0:
            raise ValueError("Retention batch size must be positive")
        with self.env["cyclos.user.sync"]._queue_lock() as locked:
            if not locked:
                return
            currencies = self.sudo().with_context(active_test=False).search([
                ("engine", "=", "cyclos"), "|", ("cyclos_sync_retention_days", ">", 0),
                ("cyclos_sync_retention_line_limit", ">", 0),
            ])
            for currency in currencies:
                currency._prune_cyclos_journal(batch_size)

    def _prune_cyclos_journal(self, batch_size):
        self.ensure_one()
        Entry = self.env["cyclos.user.sync.entry"]
        lines_domain = [("plan_id.currency_id", "=", self.id)]
        cutoff = fields.Datetime.now() - timedelta(days=self.cyclos_sync_retention_days)
        removed_entries = removed_lines = 0
        ## First remove old entries, including resolved undo data; then meet the line cap where safe.
        for by_age in (True, False):
            limit = self.cyclos_sync_retention_line_limit
            if by_age and not self.cyclos_sync_retention_days or not by_age and not limit:
                continue
            excess = self.env["cyclos.user.sync.line"].search_count(lines_domain) - limit if not by_age else 0
            base = lines_domain + [("state", "!=", "sending")]
            if by_age:
                base += [("create_date", "<", cutoff)]
            offset = 0
            while by_age or excess > 0:
                batch = Entry.search(base, order="create_date, id", limit=batch_size, offset=offset)
                if not batch:
                    break
                protected = self._protected_cyclos_journal_entries(batch, by_age)
                delete = Entry.browse()
                count = 0
                for entry in batch:
                    if entry in protected or entry._is_frozen() and not by_age:
                        continue
                    size = len(entry.line_ids)
                    if not by_age and not size:
                        continue
                    delete |= entry
                    count += size
                    if not by_age and count >= excess:
                        break
                ## Only retained rows remain ahead of the next batch.
                offset += len(batch) - len(delete)
                if delete:
                    removed_entries += len(delete)
                    removed_lines += count
                    excess -= count
                    delete._workflow().unlink()
        _logger.info("Cyclos journal for currency #%s: removed %s entries and %s field lines",
                     self.id, removed_entries, removed_lines)

    def _protected_cyclos_journal_entries(self, entries, by_age):
        Plan = self.env["cyclos.user.sync"]
        history = Plan._retry_history([("wallet_id", "in", entries.wallet_id.ids)])
        latest, applied_at = {}, {}
        retry_wallets = set(history.filtered("automatic").wallet_id.ids)
        missing = set(history.filtered(lambda entry: entry.state == "missing").wallet_id.ids)
        for entry in history:
            wallet_id = entry.wallet_id.id
            latest.setdefault(wallet_id, entry.id)
            if entry.state == "applied":
                applied_at[wallet_id] = max(applied_at.get(wallet_id, 0), entry.read_started_at)
        missing_users = Plan._missing_wallets(history)
        return entries.filtered(lambda entry: (
            (entry.wallet_id.id in retry_wallets or not by_age) and entry.id == latest.get(entry.wallet_id.id)
            or entry.state == "missing" and entry.wallet_id.id in missing_users
            or entry.state == "applied" and entry.wallet_id.id in missing
            or entry.state == "partial" and (
                not entry.wallet_id or applied_at.get(entry.wallet_id.id, 0)
                <= entry.write_date.replace(tzinfo=timezone.utc).timestamp()
            )
        ))
