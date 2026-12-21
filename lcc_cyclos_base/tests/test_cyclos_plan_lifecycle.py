import json
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

import requests
from lxml import etree
from odoo.exceptions import AccessError, UserError
from odoo.sql_db import db_connect
from odoo.tests.common import new_test_user

from ..models.cyclos_sync_plan import QUEUE_LOCK
from .common import FakeCyclosUsers, REQUEST_PATH, cyclos_answer
from .test_cyclos_user_fields import CyclosUserFieldsCase


class TestCyclosPlanLifecycle(CyclosUserFieldsCase):
    def _plan(self, *ids, **values):
        currency = self._currency({"city": "partner_id.city"})
        for uid in ids:
            self._wallet(currency, cyclos_id=uid)
        return self._definition(currency, **values).with_env(self.env)

    def _fake(self, *ids, **kwargs):
        return FakeCyclosUsers(edit_data={uid: {"version": 2, "customValues": {"city": "Old"}}
                                           for uid in ids}, **kwargs)

    def _assert_dialog(self, action, preview):
        self.assertIsInstance(action, dict)
        self.assertEqual(action["type"], "ir.actions.act_window")
        self.assertEqual(action["res_model"], preview._name)
        self.assertEqual(action["res_id"], preview.id)
        self.assertEqual(action["views"][0][1], "form")
        self.assertEqual(action["target"], "new")
        self.assertEqual(action["context"]["dialog_size"], "extra-large")

    def test_preview_dialog_and_fresh_read_after_done(self):
        plan = self._plan("77")
        fake = self._fake("77")
        with patch(REQUEST_PATH, side_effect=fake):
            action = plan.action_preview()
            preview = self.env["cyclos.user.sync.preview"].browse(action["res_id"])
            self._assert_dialog(action, preview)
            preview.action_apply()
            self.assertEqual(preview.state, "done")
            fake.calls.clear()
            new = self._open_preview(plan)
        self.assertFalse(preview.exists())
        self.assertEqual(new.entry_ids.state, "unchanged")
        self.assertEqual([method for method, _, _ in fake.calls], ["get", "get"])
        self.assertEqual(plan.entry_ids.state, "applied")

    def test_reopen_reading_preserves_partial_comparison(self):
        plan = self._plan("71", "72", wallet_limit=1)
        preview = self._open_preview(plan)
        fake = self._fake("71", "72")
        with patch(REQUEST_PATH, side_effect=fake):
            plan._process_queue(50)
            self.assertEqual(preview.state, "reading")
            rows = preview.entry_ids
            fake.calls.clear()
            self._assert_dialog(plan.action_preview(), preview)
            self.assertFalse(fake.calls)
            self.assertEqual(preview.entry_ids, rows)
            plan._process_queue(50)
        self.assertEqual(preview.state, "ready")
        self.assertEqual([url.split("/api")[1] for _, url, _ in fake.calls], ["/72/group", "/users/72/data-for-edit"])

    def test_inline_apply_shares_queue_lock_and_keeps_log_after_close(self):
        plan = self._plan("77")
        fake = self._fake("77")
        with patch(REQUEST_PATH, side_effect=fake):
            preview = self._open_preview(plan)
        self.assertNotIn("state", plan._fields)
        self.assertFalse(plan.entry_ids)
        self.assertEqual(preview.state, "ready")
        row, line = preview.entry_ids, preview.line_ids
        self.assertEqual((line.name, line.expression, line.cyclos_value, line.odoo_value, line.action),
                         ("city", "partner_id.city", "Old", "Nantes", "replace"))
        with db_connect(self.cr.dbname).cursor() as holder, patch(REQUEST_PATH) as http:
            holder.execute("SELECT pg_advisory_xact_lock(%s)", [QUEUE_LOCK])
            with self.assertRaisesRegex(UserError, "A synchronization pass is running"):
                preview.action_apply()
            http.assert_not_called()
        with patch(REQUEST_PATH, side_effect=fake):
            self._assert_dialog(preview.action_apply(), preview)
        self.assertEqual((preview.state, row.log_id.state), ("done", "applied"))
        self.assertEqual(len(fake.sent("put", "/users/77")), 1)
        with self.assertRaises(UserError):
            preview.action_apply()
        self.assertEqual(preview.action_close(), {"type": "ir.actions.act_window_close"})
        self.assertFalse(preview.exists() or row.exists() or line.exists())
        self.assertEqual(plan.entry_ids.line_ids.expression, "partner_id.city")
        plan.name = "Editable after apply"
        with self.assertRaises(UserError):
            plan.unlink()

    def test_new_preview_reads_again_and_replaces_previous(self):
        plan = self._plan("77")
        fake = self._fake("77")
        with patch(REQUEST_PATH, side_effect=fake):
            old = self._open_preview(plan)
            fake.edit_data["77"]["customValues"]["city"] = "Nantes"
            new = self._open_preview(plan)
        self.assertFalse(old.exists())
        self.assertEqual(new.entry_ids.state, "unchanged")
        self.assertFalse(new.can_apply or plan.entry_ids)
        self.assertEqual(new._transient_max_hours, 24)
        for rows in (new.entry_ids, new.line_ids):
            self.assertTrue(rows._transient)
            self.assertGreater(rows._transient_max_hours, 24)

    def test_batches_and_applying_guards(self):
        plan = self._plan("71", "72", wallet_limit=1)
        fake = self._fake("71", "72", refuse={"72"})
        with patch(REQUEST_PATH, side_effect=fake):
            preview = self._open_preview(plan)
            self.assertFalse(fake.calls)
            self.assertTrue(preview.in_progress)
            plan._process_queue(50)
            self.assertEqual(preview.entry_ids.mapped("state"), ["ready", "pending"])
            with self.assertRaises(UserError):
                preview.action_apply()
            plan._process_queue(50)
            self.assertFalse(preview.in_progress or plan.entry_ids)
            self.assertEqual(preview.replace_count, 2)
            self._assert_dialog(preview.action_apply(), preview)
            self.assertTrue(preview.in_progress)
            self.assertFalse(plan.entry_ids)
            for action in (preview.action_close, plan.unlink,
                           lambda: plan.write({"name": "Edited"})):
                with self.assertRaises(UserError), self.cr.savepoint():
                    action()
            plan._process_queue(50)
            self.assertEqual(preview.state, "applying")
            self.assertEqual(plan.entry_ids.state, "applied")
            with patch(REQUEST_PATH) as http:
                self._assert_dialog(plan.action_preview(), preview)
                http.assert_not_called()
            plan._process_queue(50)
            self.assertEqual(len(fake.sent("put", "/users/71")), 1)
            self.assertFalse(preview.in_progress)
            self.assertEqual(preview.state, "done")
            self.assertEqual(plan.refused_count, 1)
            fake.refuse.clear()
            again = self._open_preview(plan)
            plan._process_queue(50)
            plan._process_queue(50)
            again.action_apply()
            plan._process_queue(50)
            plan._process_queue(50)
        self.assertEqual(len(plan.entry_ids), 3)
        self.assertEqual(plan.refused_count, 0)
        self.assertFalse(plan.entry_ids.search(plan.action_attention_entries()["domain"]))

    def test_preview_refusals_and_missing_logged_only_on_apply(self):
        plan = self._plan("77")
        for state, fake in (("refused", self._fake("77", editable=())),
                            ("missing", lambda method, url, **kw: cyclos_answer(url, 404, {}))):
            previous = plan.entry_ids
            with patch(REQUEST_PATH, side_effect=fake):
                preview = self._open_preview(plan)
            self.assertEqual(plan.entry_ids, previous)
            self.assertEqual(preview.entry_ids.state, state)
            self.assertTrue(preview.can_apply)
            with patch(REQUEST_PATH) as http:
                preview.action_apply()
            http.assert_not_called()
            self.assertEqual((plan.entry_ids - previous).state, state)

    def test_failed_preview_never_logged(self):
        plan = self._plan("77")
        with patch(REQUEST_PATH, side_effect=requests.ConnectionError("offline")):
            preview = self._open_preview(plan)
        self.assertEqual(preview.entry_ids.state, "failed")
        self.assertFalse(preview.can_apply or plan.entry_ids or preview.entry_ids.wallet_id.cyclos_user_sync_error)

    def test_changed_since_preview_does_not_log(self):
        plan = self._plan("77")
        with patch(REQUEST_PATH, side_effect=self._fake("77")):
            preview = self._open_preview(plan)
        preview.entry_ids.wallet_id.partner_id.city = "Edited"
        with patch(REQUEST_PATH) as http:
            preview.action_apply()
        http.assert_not_called()
        self.assertEqual(preview.entry_ids.state, "changed")
        self.assertFalse(plan.entry_ids)

    def test_version_conflict_refused(self):
        plan = self._plan("77")
        with patch(REQUEST_PATH, side_effect=self._fake("77")):
            preview = self._open_preview(plan)
        with patch(REQUEST_PATH, return_value=cyclos_answer("/users/77", 409, {"code": "staleEntity"})):
            preview.action_apply()
        self.assertEqual(plan.entry_ids.state, "refused")
        self.assertIn("changed since the preview", plan.entry_ids.error)

    def test_automatic_noop_removes_transients(self):
        plan = self._plan("77", automatic=True)
        fake = self._fake("77")
        fake.edit_data["77"]["customValues"]["city"] = "Nantes"
        with patch(REQUEST_PATH, side_effect=fake):
            plan._process_queue(50)
        self.assertFalse(plan.entry_ids)
        self.assertFalse(self.env["cyclos.user.sync.preview"].search([("plan_id", "=", plan.id)]))
        self.assertFalse(self.env["res.partner.backend"].search(plan._scope()).cyclos_user_sync_needed)

    def test_import_guard_and_no_log_when_changed(self):
        plan = self._plan("77", direction="import")
        with patch(REQUEST_PATH, side_effect=self._fake("77")):
            preview = self._open_preview(plan)
        self.assertEqual(preview.build_company_ids, self.env.companies.ids)
        contact = preview.entry_ids.wallet_id.partner_id
        contact.city = "New"
        preview.action_apply()
        self.assertEqual(contact.city, "New")
        self.assertEqual(preview.entry_ids.state, "changed")
        self.assertFalse(plan.entry_ids)

    def test_duplicate_and_delete_preserve_history(self):
        plan = self._plan("77", name="Export", sequence=12, never_empty=False, wallet_limit=3, drain=True)
        self.env["cyclos.user.sync.entry"]._workflow().create({"plan_id": plan.id, "state": "failed"})
        for automatic in (False, True):
            plan.automatic = automatic
            copy = plan.copy({"automatic": True, "entry_ids": [(6, 0, plan.entry_ids.ids)]})
            self.assertEqual(copy.name, "Export (copy)")
            self.assertFalse(copy.automatic or copy.entry_ids)
            for field in ("currency_id", "direction", "mapping_id", "wallet_domain", "sequence",
                          "never_empty", "wallet_limit", "drain"):
                self.assertEqual(copy[field], plan[field])
            with self.assertRaises(UserError):
                (copy | plan).unlink()
            self.assertTrue(copy.exists())
            copy.unlink()
            self.assertFalse(copy.exists())

    def test_manager_cannot_delete_or_copy_another_users_plan(self):
        plan = self._plan("77")
        user = new_test_user(self.env, login="lifecycle-manager", groups=(
            "base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager"
        ))
        for method in ("unlink", "copy", "action_preview"):
            with self.assertRaises(AccessError):
                getattr(plan.with_user(user), method)()

    def test_preview_form_refreshes_itself_while_in_progress(self):
        view = self.env.ref("lcc_cyclos_base.cyclos_user_sync_preview_view_form")
        for user in (new_test_user(self.env, login="refresh-manager", groups=(
                "base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager")),
                self.env.ref("base.user_admin")):
            arch = etree.fromstring(self.env[view.model].with_user(user).get_view(view.id, "form")["arch"])
            field, = arch.xpath("//field[@widget='cyclos_sync_autorefresh']")
            self.assertEqual(field.get("name"), "in_progress")
            self.assertFalse(json.loads(field.get("modifiers", "{}")).get("invisible"))

    def test_wallet_buttons_only_open_prefilled_plan_form(self):
        wallet = self._wallet(self._currency())
        for direction, button in (("import", wallet.cyclos_preview_import), ("export", wallet.cyclos_sync_user_fields)):
            with patch(REQUEST_PATH) as http:
                action = button()
            http.assert_not_called()
            self.assertEqual(action["res_model"], "cyclos.user.sync")
            self.assertEqual(action["context"]["default_direction"], direction)
            self.assertEqual(action["context"]["default_currency_id"], wallet.alt_currency_id.id)
            self.assertEqual(action["context"]["default_wallet_domain"], repr([("id", "=", wallet.id)]))
            self.assertFalse(wallet.alt_currency_id.cyclos_sync_plan_ids)

    def test_migration_keeps_only_outcomes(self):
        plan = self._plan("77", name="Keep")
        self.env.flush_all()
        self.cr.execute("ALTER TABLE cyclos_user_sync ADD COLUMN IF NOT EXISTS state varchar")
        for state in ("pending", "ready", "queued", "stale", "applied", "sending", "refused", "failed",
                      "partial", "missing", "uncertain", "mismatch"):
            self.cr.execute("INSERT INTO cyclos_user_sync_entry (plan_id, state, requests, written_count) "
                            "VALUES (%s, %s, '[]', 0) RETURNING id", (plan.id, state))
            self.cr.execute("INSERT INTO cyclos_user_sync_line (entry_id, name, action) VALUES (%s, 'city', 'fill')",
                            (self.cr.fetchone()[0],))
        self.cr.execute("INSERT INTO cyclos_user_sync_entry (plan_id, state, requests, written_count) "
                        "VALUES (%s, 'applied', '[{}]', 0), (%s, 'applied', NULL, 1)", (plan.id, plan.id))
        path = Path(__file__).resolve().parents[1] / "migrations/16.0.1.18.0/post-migrate.py"
        with patch(REQUEST_PATH) as http:
            run_path(str(path))["migrate"](self.cr, "16.0.1.17.0")
        http.assert_not_called()
        self.env.invalidate_all()
        self.assertEqual(plan.name, "Keep")
        self.assertCountEqual(plan.entry_ids.mapped("state"), ["applied", "applied", "uncertain", "uncertain",
                              "refused", "failed", "partial", "missing", "mismatch"])
        self.assertEqual(len(plan.entry_ids.line_ids), 7)
        self.cr.execute("SELECT 1 FROM information_schema.columns WHERE table_name='cyclos_user_sync' AND column_name='state'")
        self.assertFalse(self.cr.fetchone())
