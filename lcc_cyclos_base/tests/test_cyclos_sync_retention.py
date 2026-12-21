from datetime import timedelta

from odoo import fields
from odoo.exceptions import ValidationError

from .test_cyclos_user_fields import CyclosUserFieldsCase


class TestCyclosSyncRetention(CyclosUserFieldsCase):
    def _entry(self, plan, days, *, wallet=None, state="failed", automatic=False, lines=1, **values):
        entry = self.env["cyclos.user.sync.entry"]._workflow().create({
            "plan_id": plan.id, "wallet_id": wallet.id if wallet else False,
            "state": state, "automatic": automatic, **values,
            "line_ids": [fields.Command.create({"name": str(i), "action": "fill"}) for i in range(lines)],
        })
        self.env.flush_all()
        self.cr.execute("UPDATE cyclos_user_sync_entry SET create_date = %s WHERE id = %s",
                        (fields.Datetime.now() - timedelta(days=days), entry.id))
        entry.invalidate_recordset(["create_date"])
        return entry

    def _cleanup(self):
        self.env["res.alt.currency"]._cron_cyclos_sync_retention(batch_size=1)

    def test_age_limit_keeps_plan_and_chatter_and_other_currency(self):
        currency = self._currency()
        other = self._currency(ident="other")
        plan = self._definition(currency)
        note = plan.message_post(body="Preserved discussion", subtype_xmlid="mail.mt_comment")
        old = self._entry(plan, 100, state="applied", accepted_count=1)
        lines = old.line_ids
        recent = self._entry(plan, 2)
        unaffected = self._entry(self._definition(other), 100)
        self._cleanup()
        self.assertTrue(old.exists())
        currency.cyclos_sync_retention_days = 30
        self._cleanup()
        self.assertFalse(old.exists() or lines.exists())
        self.assertEqual((recent | unaffected).exists(), recent | unaffected)
        self.assertTrue(plan.exists() and note.exists())

    def test_line_limit_removes_whole_oldest_entries_but_not_undo(self):
        currency = self._currency()
        plan = self._definition(currency)
        protected = self._entry(plan, 100, state="applied", accepted_count=1)
        oldest = self._entry(plan, 50, lines=2)
        recent = self._entry(plan, 10, lines=2)
        currency.cyclos_sync_retention_line_limit = 3
        self._cleanup()
        self.assertFalse(oldest.exists())
        self.assertEqual((protected | recent).exists(), protected | recent)
        self.assertEqual(currency.cyclos_sync_retention_lines, 3)

    def test_combined_limits_apply_age_then_line_cap(self):
        currency = self._currency()
        plan = self._definition(currency)
        expired_undo = self._entry(plan, 50, state="applied", accepted_count=1)
        oldest = self._entry(plan, 20, lines=2)
        newest = self._entry(plan, 10, lines=2)
        currency.write({"cyclos_sync_retention_days": 30, "cyclos_sync_retention_line_limit": 2})
        self._cleanup()
        self.assertFalse((expired_undo | oldest).exists())
        self.assertEqual(newest.exists(), newest)
        self.assertEqual(currency.cyclos_sync_retention_entries, 1)

    def test_cleanup_protects_unresolved_sends_retry_and_sending_marker(self):
        currency = self._currency()
        wallet = self._wallet(currency, cyclos_id="77")
        second = self._wallet(currency, cyclos_id="88")
        running = self._definition(currency, automatic=True)
        active = self._entry(self._definition(currency), 100, state="sending")
        uncertain = self._entry(running, 100, wallet=wallet, state="uncertain", automatic=True)
        superseded = self._entry(running, 100, wallet=second, automatic=True)
        retry = self._entry(running, 80, wallet=second, automatic=True)
        mismatch = self._entry(running, 80, wallet=self._wallet(currency, cyclos_id="99"),
                               state="mismatch", automatic=True, accepted_count=1)
        currency.write({"cyclos_sync_retention_days": 30, "cyclos_sync_retention_line_limit": 1})
        self._cleanup()
        protected = active | uncertain | retry | mismatch
        self.assertEqual(protected.exists(), protected)
        self.assertFalse(superseded.exists())
        later = self._entry(running, 5, wallet=wallet, state="failed", automatic=True)
        self._cleanup()
        self.assertFalse(uncertain.exists())
        self.assertTrue(later.exists())

    def test_uncertainty_no_longer_pins_old_applied_exports(self):
        currency = self._currency()
        wallet = self._wallet(currency)
        plan = self._definition(currency)
        applied = self._entry(plan, 100, wallet=wallet, state="applied", accepted_count=1)
        uncertain = self._entry(plan, 5, wallet=wallet, state="uncertain")
        currency.cyclos_sync_retention_days = 30
        self._cleanup()
        self.assertFalse(applied.exists())
        self.assertTrue(uncertain.exists())

    def test_statistics_and_optional_limits(self):
        currency = self._currency()
        plan = self._definition(currency)
        oldest = self._entry(plan, 40, lines=3)
        self._entry(plan, 2, lines=6)
        self.assertEqual(currency.cyclos_sync_retention_entries, 2)
        self.assertEqual(currency.cyclos_sync_retention_lines, 9)
        self.assertEqual(currency.cyclos_sync_retention_oldest, oldest.create_date)
        self.assertAlmostEqual(currency.cyclos_sync_retention_lines_per_day, 6 / 30)
        self.assertGreater(currency.cyclos_sync_retention_size_mb, 0)
        currency.cyclos_sync_retention_line_limit = 2
        self.assertLess(currency.cyclos_sync_retention_projected_mb, currency.cyclos_sync_retention_size_mb)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            currency.cyclos_sync_retention_days = -1

    def test_empty_manual_plan_survives_and_partial_requires_resolution(self):
        currency = self._currency()
        wallet = self._wallet(currency)
        plan = self._definition(currency)
        message = plan.message_post(body="Keep this discussion", subtype_xmlid="mail.mt_comment")
        partial = self._entry(plan, 100, wallet=wallet, state="partial", accepted_count=1)
        currency.cyclos_sync_retention_days = 7
        self._cleanup()
        self.assertTrue(partial.exists())
        self._entry(self._definition(currency), 1, wallet=wallet, state="applied",
                    read_started_at=plan._queue_event_time() + 1)
        self._cleanup()
        self.assertFalse(plan.entry_ids)
        self.assertTrue(plan.exists() and message.exists())

    def test_completed_manual_wallet_without_retry_history_expires_by_age(self):
        currency = self._currency()
        wallet = self._wallet(currency)
        plan = self._definition(currency)
        self._entry(plan, 100, wallet=wallet, state="applied", accepted_count=1)
        currency.cyclos_sync_retention_days = 7
        self._cleanup()
        self.assertTrue(plan.exists())
        self.assertFalse(plan.entry_ids)
