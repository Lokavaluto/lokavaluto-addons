from pathlib import Path
from runpy import run_path
from unittest.mock import patch

import requests
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from .common import FakeCyclosUsers, REQUEST_PATH, cyclos_answer
from .test_cyclos_user_fields import CyclosUserFieldsCase


@tagged("post_install", "-at_install")
class TestCyclosSyncErrors(CyclosUserFieldsCase):
    def _running(self):
        currency = self._currency({"name": '"Updated"'})
        admin = self.env.ref("base.user_admin")
        plan = self._definition(currency.with_user(admin), automatic=True).sudo()
        wallet = self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": {"name": "Old", "version": 2}})
        return plan, wallet, fake

    def _discussion(self, plan):
        return plan.message_ids.filtered(lambda message: message.subtype_id == self.env.ref("mail.mt_comment"))

    def test_followers_receive_one_discussion_for_repeat_errors(self):
        plan, wallet, _fake = self._running()
        creator = plan.create_uid.partner_id
        self.assertIn(creator, plan.message_partner_ids)
        follower = new_test_user(self.env, login="sync-error-follower", groups="base.group_system",
                                 notification_type="inbox").partner_id
        plan.message_subscribe(partner_ids=follower.ids)
        def fail_write(method, url, **kwargs):
            if method == "put":
                raise RuntimeError("offline")
            return _fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=fail_write):
            wallet._cron_cyclos_sync_user_fields()
            notice = self._discussion(plan).ensure_one()
            self.assertIn(follower, notice.notification_ids.res_partner_id)
            self.assertIn("offline", plan.entry_ids.error)
            self.assertEqual(plan.entry_ids.state, "failed")
            self.assertIn("/web#", notice.body)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(self._discussion(plan), notice)
        with patch(REQUEST_PATH, side_effect=self._fake_write_error(_fake, "different failure")):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(len(self._discussion(plan)), 2)
        copy = plan.copy()
        self.assertIn(copy.create_uid.partner_id, copy.message_partner_ids)

    def test_lost_response_rechecks_without_duplicate_write_or_todo(self):
        plan, wallet, fake = self._running()

        def lose_response(method, url, **kwargs):
            response = fake(method, url, **kwargs)
            if method == "put":
                raise requests.Timeout("write result unknown")
            return response

        with patch(REQUEST_PATH, side_effect=lose_response):
            wallet._cron_cyclos_sync_user_fields()
        entry = plan.entry_ids.ensure_one()
        self.assertEqual(entry.state, "uncertain")
        self.assertFalse(wallet.activity_ids)
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertNotEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)
        self.assertNotIn(wallet, wallet.search(plan.action_blocked_wallets()["domain"]))
        fake.calls.clear()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([(m, url.split("/api")[1]) for m, url, _ in fake.calls], [
            ("get", "/77/group"), ("get", "/users/77/data-for-edit"),
        ])
        self.assertEqual(entry.state, "uncertain")
        self.assertEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)
        self.assertFalse(wallet.cyclos_user_sync_needed or wallet.cyclos_user_sync_error)
        self.assertFalse(wallet.activity_ids)

    def test_migration_unlinks_only_referenced_uncertain_todos_silently(self):
        path = Path(__file__).resolve().parents[1] / "migrations/16.0.1.17.0/post-migrate.py"
        migrate = run_path(str(path))["migrate"]
        wallet = self._wallet(self._currency())
        self.assertNotIn("cyclos_uncertain_activity_id", wallet._fields)
        migrate(self.cr, "16.0.1.16.0")
        todo = wallet.activity_schedule("mail.mail_activity_data_todo", summary="Check uncertain Cyclos send")
        keep = wallet.activity_schedule("mail.mail_activity_data_todo", summary=todo.summary)
        self.env.flush_all()
        self.cr.execute("ALTER TABLE res_partner_backend ADD COLUMN IF NOT EXISTS cyclos_uncertain_activity_id integer")
        self.cr.execute("UPDATE res_partner_backend SET cyclos_uncertain_activity_id = %s WHERE id = %s",
                        (todo.id, wallet.id))
        messages = wallet.message_ids
        with patch.object(type(wallet), "message_post") as post:
            migrate(self.cr, "16.0.1.16.0")
            post.assert_not_called()
        self.env.invalidate_all()
        self.assertFalse(todo.exists())
        self.assertTrue(keep.exists())
        self.assertEqual(wallet.message_ids, messages)

    def test_missing_user_group_read_is_reported_once_and_not_retried(self):
        plan, wallet, fake = self._running()
        response = requests.Response()
        response.status_code = 404
        response.url = "https://cyclos.example.test/api/77/group"
        with patch(REQUEST_PATH, side_effect=requests.HTTPError("not found", response=response)) as http:
            wallet._cron_cyclos_sync_user_fields()
            self.assertEqual(plan.entry_ids.state, "missing")
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(http.call_count, 1)
        self.assertEqual(len(self._discussion(plan)), 1)
        self.assertIn(wallet, wallet.search(plan.action_blocked_wallets()["domain"]))
        with patch(REQUEST_PATH, side_effect=fake):
            self._preview_wallet(wallet).preview_id.action_apply()
        self.assertNotIn(wallet, wallet.search(plan.action_blocked_wallets()["domain"]))

    def test_group_read_refusal_blocks_same_values(self):
        plan, wallet, _fake = self._running()
        response = requests.Response()
        response.status_code = 403
        response.url = "https://cyclos.example.test/api/77/group"
        with patch(REQUEST_PATH, side_effect=requests.HTTPError("forbidden", response=response)) as http:
            wallet._cron_cyclos_sync_user_fields()
            self.assertEqual(plan.entry_ids.state, "refused")
            self.assertEqual(wallet.cyclos_user_values_refused, wallet.cyclos_user_values)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(http.call_count, 1)

    def test_create_and_duplicate_subscribe_the_actual_creator(self):
        currency = self._currency()
        admin = self.env.ref("base.user_admin")
        plan = self.env["cyclos.user.sync"].with_user(admin).create({"currency_id": currency.id, "name": "Plan"})
        self.assertIn(admin.partner_id, plan.message_partner_ids)
        user = new_test_user(self.env, login="second-admin", groups="base.group_system")
        duplicate = plan.with_user(user).copy()
        self.assertIn(user.partner_id, duplicate.message_partner_ids)
        self.assertNotIn(admin.partner_id, duplicate.message_partner_ids)

    def _fake_write_error(self, fake, message):
        def fail(method, url, **kwargs):
            if method == "put" and url.endswith("/users/77"):
                raise RuntimeError(message)
            return fake(method, url, **kwargs)
        return fail

    def test_preview_after_failed_write_and_suspend_stops_export(self):
        plan, wallet, fake = self._running()
        other = self._wallet(plan.currency_id, cyclos_id="88")
        fake.edit_data["88"] = {"name": "Other", "version": 2}

        with patch(REQUEST_PATH, side_effect=self._fake_write_error(fake, "unexpected write error")):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(plan.entry_ids.filtered(lambda e: e.wallet_id == other).state, "applied")
        self.assertEqual(plan.failed_count, 1)
        plan.action_suspend()
        self.assertFalse(plan.automatic)
        with patch(REQUEST_PATH, side_effect=fake):
            retry = self._open_preview(plan)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(retry.entry_ids.filtered(lambda e: e.state == "ready").wallet_id, wallet)
        self.assertEqual(retry.unchanged_count, 1)
        self.assertFalse(fake.sent("put", "/users/77"))

    def test_two_refusals_one_notice_and_blocked_wallets(self):
        plan, wallet, fake = self._running()
        other = self._wallet(plan.currency_id, cyclos_id="88")
        fake.edit_data["88"] = {"name": "Other", "version": 2}
        fake.refuse.update(["77", "88"])
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(plan.refused_count, 2)
        self.assertIn("Refused: 2", self._discussion(plan).ensure_one().body)
        blocked = plan.action_blocked_wallets()
        self.assertEqual(wallet.search(blocked["domain"]), wallet | other)
        with patch(REQUEST_PATH) as http:
            wallet._cron_cyclos_sync_user_fields()
        http.assert_not_called()

    def test_manual_change_preserves_preview_without_notifying_creator(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        manager = new_test_user(self.env, login="error-manager", notification_type="inbox",
                                groups="base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager")
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(edit_data={"77": {"name": "Old", "version": 2}})):
            row = self._preview_wallet(wallet.with_user(manager))
        plan = row.plan_id
        self.assertIn(manager.partner_id, plan.message_partner_ids)
        wallet.partner_id.name = "Changed"
        with patch(REQUEST_PATH) as http:
            row.preview_id.action_apply()
        http.assert_not_called()
        self.assertEqual(row.state, "changed")
        self.assertEqual(row.line_ids.cyclos_value, "Old")
        self.assertFalse(plan.entry_ids or self._discussion(plan))

    def test_selection_distinguishes_build_and_write_failures(self):
        for error, expected in ((ValueError("rejected"), "refused"),
                                (requests.ConnectionError("offline"), "failed"),
                                (requests.Timeout("no read response"), "failed"),
                                (RuntimeError("unexpected"), "failed")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.env["cyclos.user.sync.preview.wallet"]._error_state(error), expected)

    def test_custom_field_validation_error_is_a_readable_refusal(self):
        plan, wallet, fake = self._running()
        refusal = {"code": "validation", "customFields": ["website"],
                   "customFieldErrors": {"website": ["Site internet doit être une adresse URL valide"]}}

        def refuse_website(method, url, **kwargs):
            if method == "put":
                fake.calls.append((method, url, kwargs))
                return cyclos_answer(url, 422, refusal)
            return fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=refuse_website):
            wallet._cron_cyclos_sync_user_fields()
        entry = plan.entry_ids
        self.assertEqual(entry.state, "refused", entry.error)
        self.assertEqual(
            entry.error,
            "Cyclos serveur complained about:\n  - website: Site internet doit être une adresse URL valide",
        )
        self.assertEqual(wallet.cyclos_user_sync_error, entry.error)
        self.assertEqual(wallet.cyclos_user_values_refused, wallet.cyclos_user_values)
        self.assertFalse(wallet.cyclos_user_sync_needed)
