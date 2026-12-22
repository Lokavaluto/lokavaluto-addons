import json
from unittest.mock import patch

import requests
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import FakeCyclosUsers, PROFESSIONAL, REQUEST_PATH, cyclos_answer
from .test_cyclos_user_fields import CyclosUserFieldsCase
from .test_cyclos_user_fields_sync import CYCLOS_USER

PLAN_LOGGER = "odoo.addons.lcc_cyclos_base.models.cyclos_sync_plan"


@tagged("post_install", "-at_install")
class TestCyclosSyncPlan(CyclosUserFieldsCase):
    """Stored previews, replay, and automatic retries of Cyclos plans."""

    def test_manual_export_keeps_original_expressions(self):
        expressions = {
            "city": "=partner_id.city",
            "address.location.latitude": '"47.2"',
            "address.location.longitude": '"-1.5"',
        }
        currency = self._currency(expressions)
        wallet = self._wallet(currency, cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry = self._preview_wallet(wallet)
        self.assertEqual(entry.state, "ready", entry.error)
        currency.cyclos_user_mapping_id.line_ids.filtered(lambda line: line.name == "city").value = '"New"'
        self.env.invalidate_all()
        self.assertEqual({line.name: line.expression for line in entry.line_ids}, expressions)

    def test_export_expression_uses_group_override(self):
        currency = self._currency({"city": '"Default"'})
        group = currency._cyclos_group(PROFESSIONAL)
        currency.cyclos_user_mapping_id.write({"line_ids": [(0, 0, {
            "name": "city", "value": "partner_id.city", "group_ids": [(6, 0, group.ids)],
        })]})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.groups["77"] = PROFESSIONAL
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._preview_wallet(wallet)
        self.assertEqual(entry.line_ids.odoo_value, "Nantes")
        self.assertEqual(entry.line_ids.expression, "partner_id.city")

    def test_export_ignores_surrounding_whitespace(self):
        wallet = self._wallet(self._currency({"city": "partner_id.city"}), cyclos_id="77", city="x ")
        fake = self._remote({**CYCLOS_USER, "customValues": {"city": "x"}})
        with patch(REQUEST_PATH, side_effect=fake):
            row = self._preview_wallet(wallet)
        self.assertEqual(row.state, "unchanged", row.error)
        self.assertFalse(row.line_ids or row.requests)

    def test_verify_trimmed_export_preserves_payload(self):
        currency = self._currency({"firstname": '" Essai"', "name": '" Essai TEST STEPHAN 4 PRO"',
                                   "address.city": '" Lyon "'})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.field_actions["firstname"] = {"edit": True}
        with patch(REQUEST_PATH, side_effect=fake):
            row = self._preview_wallet(wallet)
            row.preview_id.action_apply()
        user, = fake.sent("put", "/users/77")
        self.assertEqual(user["customValues"]["firstname"], " Essai")
        self.assertEqual(user["name"], " Essai TEST STEPHAN 4 PRO")
        self.assertEqual(fake.sent("put", "/addresses/5")[0]["city"], " Lyon ")
        self.assertEqual(fake.edit_data["77"]["customValues"]["firstname"], "Essai")
        self.assertEqual(fake.edit_data["77"]["name"], "Essai TEST STEPHAN 4 PRO")
        self.assertEqual(fake.address_edit["5"]["city"], "Lyon")
        self.assertEqual(row.log_id.state, "applied", row.error)
        self.assertFalse(wallet.cyclos_user_values_refused or wallet.cyclos_user_sync_error)
        self.assertEqual(wallet.cyclos_user_values_sent, row.values_snapshot)
        with patch(REQUEST_PATH, side_effect=fake):
            again = self._open_preview(row.plan_id)
        self.assertFalse(again.line_ids or again.entry_ids.requests)

    def test_export_preserves_internal_whitespace_difference(self):
        wallet = self._wallet(self._currency({"name": '" A  B "'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote({**CYCLOS_USER, "name": "A B"})):
            row = self._preview_wallet(wallet)
        self.assertEqual((row.line_ids.action, row.line_ids.odoo_value), ("replace", " A  B "))

    def test_verify_normalized_export(self):
        wallet = self._wallet(self._currency({"other": '"12.5"', "email": "partner_id.street"}), cyclos_id="77")
        fake = self._remote()
        fake.requirements["customFields"] = [{"internalName": "other", "type": "decimal"}]

        def normalize(method, url, **kwargs):
            response = fake(method, url, **kwargs)
            if method == "put":
                fake.edit_data["77"]["customValues"]["other"] = "12.50"
            return response

        with patch(REQUEST_PATH, side_effect=normalize):
            entry = self._preview_wallet(wallet)
            fake.calls.clear()
            entry.preview_id.action_apply()
        self.assertEqual([(m, url.split("/api")[1]) for m, url, _ in fake.calls], [
            ("put", "/users/77"), ("get", "/users/77/data-for-edit"),
        ])
        self.assertEqual(entry.state, "applied", entry.error)
        self.assertEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)

    def _check_reverted_export(self, outcome):
        currency = self._currency({
            "firstname": "partner_id.city", "name": '(partner_id.city or "") + " Member"',
            "address.addressLine2": "partner_id.city", "username": '"u"',
        })
        wallet = self._wallet(currency, cyclos_id="77", city=False)
        plan = self._definition(currency, automatic=True, never_empty=False)
        fake = self._remote({**CYCLOS_USER, "customValues": {"firstname": "Old"}})
        fake.field_actions["firstname"] = {"edit": True}
        self.cr.flush()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(plan.entry_ids.state, "applied")
        confirmed = wallet.cyclos_user_values_sent
        self.assertEqual(json.loads(confirmed)["firstname"], "")

        wallet.partner_id.city = "Auto"
        self.cr.flush()
        if outcome == "partial":
            fake.refuse.add("5")
        elif outcome == "mismatch":
            fake.ignore.add("address.addressLine2")

        def send(method, url, **kwargs):
            response = fake(method, url, **kwargs)
            if outcome == "uncertain" and method == "put":
                raise requests.Timeout("Response lost after Cyclos saved the user")
            return response

        with patch(REQUEST_PATH, side_effect=send):
            wallet._cron_cyclos_sync_user_fields()
        attempt = plan.entry_ids.sorted("id")[-1]
        self.assertEqual(attempt.state, outcome, attempt.error)
        self.assertEqual(fake.edit_data["77"]["customValues"]["firstname"], "Auto")
        self.assertEqual(wallet.cyclos_user_sync_needed, outcome != "mismatch")
        if outcome == "mismatch":
            self.assertEqual(wallet.cyclos_user_values_refused, attempt.values_snapshot)
        wallet.partner_id.city = False
        self.cr.flush()
        self.assertEqual(wallet.cyclos_user_values, confirmed)
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertEqual(json.loads(wallet.cyclos_user_values_sent), {"username": "u"})

        fake.calls.clear()
        fake.refuse.clear()
        fake.ignore.clear()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([url.split("/api")[1] for _, url, _ in fake.calls[:2]],
                         ["/77/group", "/users/77/data-for-edit"])
        restored, = fake.sent("put", "/users/77")
        self.assertEqual(restored["customValues"]["firstname"], "")
        self.assertEqual(fake.edit_data["77"]["name"], "Member")
        self.assertEqual(plan.entry_ids.sorted("id").mapped("state"), ["applied", outcome, "applied"])
        self.assertEqual(wallet.cyclos_user_values_sent, confirmed)
        self.assertFalse(wallet.cyclos_user_sync_needed or wallet.cyclos_user_values_refused)

    def test_revert_after_partial_export(self):
        self._check_reverted_export("partial")

    def test_revert_after_uncertain_export(self):
        self._check_reverted_export("uncertain")

    def test_revert_after_mismatched_export(self):
        self._check_reverted_export("mismatch")

    def test_interrupted_export_preserves_kept_and_unmapped_confirmations(self):
        wallet = self._wallet(self._currency({"name": '"New"', "email": '""'}), cyclos_id="77")
        wallet.cyclos_user_values_sent = json.dumps({"name": "n", "email": "e", "legacy": "old"})
        with patch(REQUEST_PATH, side_effect=self._remote()):
            row = self._preview_wallet(wallet)
        self.assertEqual({line.name: line.action for line in row.line_ids}, {"name": "replace", "email": "keep"})
        log = row._log("sending", requests=row.requests)
        row.preview_id.action_close()
        with patch(REQUEST_PATH) as http:
            wallet._cron_cyclos_sync_user_fields()
        http.assert_not_called()
        self.assertEqual(log.state, "uncertain")
        self.assertEqual(json.loads(wallet.cyclos_user_values_sent), {"email": "e", "legacy": "old"})

    def test_verify_ignored_custom_field(self):
        currency = self._currency({"city": "partner_id.city", "name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        other = self._wallet(currency, cyclos_id="78", city="Paris")
        plan = self._definition(currency, automatic=True)
        ## Install the mapping's watched paths before simulating a later edit.
        self.cr.flush()
        user = {**CYCLOS_USER, "customValues": {"city": "Paris"}}
        fake = FakeCyclosUsers(edit_data={"77": user, "78": user}, ignore={"city"})
        sent = wallet.cyclos_user_values_sent
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        entry = plan.entry_ids.filtered(lambda e: e.wallet_id == wallet)
        self.assertEqual(entry.accepted_count, 1)
        self.assertEqual(entry.state, "mismatch", entry.error)
        for text in ("city", "Nantes", "Paris"):
            self.assertIn(text, entry.error)
        self.assertNotIn("Holder", entry.error)
        self.assertEqual(wallet.cyclos_user_values_refused, entry.values_snapshot)
        self.assertEqual(wallet.cyclos_user_sync_error, entry.error)
        self.assertEqual(wallet.cyclos_user_values_sent, sent)
        self.assertFalse(wallet.activity_ids)
        self.assertIn(wallet, wallet.search(plan.action_blocked_wallets()["domain"]))
        self.assertEqual(plan.mismatch_count, 1)
        self.assertTrue(any("Written but not matching" in m.body for m in plan.message_ids))
        self.assertEqual(plan.entry_ids.filtered(lambda e: e.wallet_id == other).state, "applied")
        self.assertTrue(plan.automatic)
        fake.ignore.clear()
        with patch(REQUEST_PATH, side_effect=fake) as http:
            wallet._cron_cyclos_sync_user_fields()
            http.assert_not_called()
            wallet.partner_id.city = "Lyon"
            self.cr.flush()
            self.assertTrue(wallet.cyclos_user_sync_needed)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([u["customValues"]["city"] for u in fake.sent("put", "/users/77")], ["Nantes", "Lyon"])
        self.assertFalse(wallet.cyclos_user_values_refused)
        self.assertEqual(wallet.cyclos_user_values_sent, wallet.cyclos_user_values)

    def test_verify_address_update(self):
        currency = self._currency({"address.city": '"Lyon"', "address.zip": "partner_id.street"})
        self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.address_configuration = {**fake.address_configuration, "requiredFields": ["city"]}
        fake.ignore.update({"address.city", "address.zip"})
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._definition(currency, never_empty=False)
            self._open_preview(plan).action_apply()
        entry = plan.entry_ids
        self.assertEqual(entry.accepted_count, 1)
        self.assertEqual(entry.state, "mismatch", entry.error)
        for text in ("address.city", "Lyon", "Paris", "address.zip", "75000"):
            self.assertIn(text, entry.error)
        self.assertEqual([url.split("/api")[1] for _, url, _ in fake.calls[-3:]], [
            "/addresses/5", "/users/77/data-for-edit", "/addresses/5/data-for-edit",
        ])

    def test_verify_created_address(self):
        currency = self._currency({"address.city": '"Lyon"', "address.zip": '"69001"',
                                   "address.addressLine1": '"1 rue Pasteur"'})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._preview_wallet(wallet)
            entry.preview_id.action_apply()
        self.assertEqual(entry.state, "applied", entry.error)
        self.assertEqual([url.split("/api")[1] for _, url, _ in fake.calls[-4:]], [
            "/77/addresses", "/users/77/data-for-edit", "/77/addresses/list-data", "/addresses/999/data-for-edit",
        ])

    def test_verify_read_failure(self):
        currency = self._currency({"name": '"New"'})
        for uid, unreachable in (("77", True), ("78", False)):
            wallet = self._wallet(currency, cyclos_id=uid)
            fake = FakeCyclosUsers(edit_data={uid: CYCLOS_USER})

            def fail_after_write(method, url, **kwargs):
                if method == "get":
                    if unreachable:
                        raise requests.ConnectionError("Cannot verify")
                    return cyclos_answer(url, 404, {"code": "notFound"})
                return fake(method, url, **kwargs)

            with patch(REQUEST_PATH, side_effect=fake):
                entry = self._preview_wallet(wallet)
            with patch(REQUEST_PATH, side_effect=fail_after_write):
                entry.preview_id.action_apply()
            self.assertEqual(entry.accepted_count, 1)
            self.assertEqual(entry.state, "uncertain", entry.error)
            self.assertFalse(wallet.activity_ids)
            self.assertNotEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)

    def test_verify_no_requests(self):
        wallet = self._wallet(self._currency({"email": "partner_id.street"}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry = self._preview_wallet(wallet)
        self.assertFalse(entry.requests)
        with patch(REQUEST_PATH) as http:
            with self.assertRaises(UserError):
                entry.preview_id.action_apply()
        http.assert_not_called()
        self.assertEqual(entry.state, "unchanged")
        self.assertFalse(entry.log_id)

    def test_decimal_format_does_not_trigger_export(self):
        wallet = self._wallet(self._currency({"other": '"12.5"'}), cyclos_id="77")
        fake = self._remote({**CYCLOS_USER, "customValues": {"other": "12.50"}})
        fake.requirements["customFields"] = [{"internalName": "other", "type": "decimal"}]
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "unchanged", entry.error)
        self.assertFalse(entry.error)
        self.assertFalse(entry.line_ids or entry.requests)
        fake.edit_data["77"]["customValues"]["other"] = "12.6"
        with patch(REQUEST_PATH, side_effect=fake):
            different = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(different.line_ids.name, "other")

    def test_changed_address_configuration_prevents_replay(self):
        wallet = self._wallet(self._currency({"address.city": '"Lyon"'}), cyclos_id="77")
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            fake.address_configuration = {**fake.address_configuration, "enabledFields": ["zip"]}
            plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertFalse(plan.plan_id.entry_ids)
        self.assertFalse(self._writes(fake))

    def test_address_configuration_rechecked_after_user_put(self):
        currency = self._currency({"name": '"New"', "address.city": '"Lyon"'})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()

        def reconfigure(method, url, **kwargs):
            response = fake(method, url, **kwargs)
            if method == "put" and url.endswith("/users/77"):
                fake.address_configuration = {**fake.address_configuration, "enabledFields": ["zip"]}
            return response

        with patch(REQUEST_PATH, side_effect=reconfigure):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "partial")
        self.assertEqual([r["entrypoint"] for r in self._writes(fake)], ["/users/77"])

    def test_interrupted_automatic_send_rechecks_after_fresh_work(self):
        currency = self._currency({"name": '"New"'})
        wallet = self._wallet(currency, cyclos_id="77")
        plan = self._definition(currency, automatic=True, wallet_limit=1)
        fake = self._remote()
        entry = plan._make_preview(wallet, automatic=True).entry_ids
        with patch(REQUEST_PATH, side_effect=fake):
            entry._build()
        entry = entry._log("sending", requests=entry.requests)
        fresh = self._wallet(currency, cyclos_id="78")
        fake.edit_data["78"] = CYCLOS_USER
        fake.edit_data["77"] = {**CYCLOS_USER, "version": 2}
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
            self.assertEqual(entry.state, "uncertain")
            self.assertTrue(wallet.cyclos_user_sync_needed)
            self.assertFalse(fresh.cyclos_user_sync_needed)
            self.assertFalse(wallet.activity_ids)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([r["entrypoint"] for r in self._writes(fake)], ["/users/78", "/users/77"])
        self.assertEqual(fake.sent("put", "/users/77")[0]["version"], 2)
        self.assertEqual(entry.state, "uncertain")
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_second_queue_runner_cannot_enter_while_locked(self):
        from odoo.sql_db import db_connect

        from ..models.cyclos_sync_plan import QUEUE_LOCK

        with db_connect(self.env.cr.dbname).cursor() as holder:
            holder.execute("SELECT pg_advisory_lock(%s)", [QUEUE_LOCK])
            try:
                Plan = self.env["cyclos.user.sync"]
                with patch.object(type(Plan), "_run_queue") as run:
                    Plan._process_queue(1)
                run.assert_not_called()
            finally:
                holder.execute("SELECT pg_advisory_unlock(%s)", [QUEUE_LOCK])

    def test_uncertain_automatic_attempt_rebuilds_before_resending(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        self._definition(wallet.alt_currency_id, automatic=True)
        fake = self._remote()

        def timeout_write(method, url, **kwargs):
            if method == "put":
                raise requests.Timeout("write result unknown")
            return fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=timeout_write):
            wallet._cron_cyclos_sync_user_fields()
        entries = self.env["cyclos.user.sync.entry"].search([("wallet_id", "=", wallet.id)])
        self.assertEqual(entries.state, "uncertain")
        self.assertTrue(wallet.cyclos_user_sync_needed)
        original = entries.requests
        fake.edit_data["77"] = {**CYCLOS_USER, "version": 3}
        fake.calls.clear()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([method for method, _, _ in fake.calls], ["get", "get", "put", "get"])
        self.assertEqual(fake.sent("put", "/users/77")[0]["version"], 3)
        self.assertEqual((entries.plan_id.entry_ids - entries).state, "applied")
        self.assertEqual((entries.state, entries.requests), ("uncertain", original))
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_queue_wakes_for_other_currency_after_failure(self):
        down = self._currency({"name": '"New"'}, ident="down")
        up = self._currency({"name": '"New"'}, ident="up")
        self._definition(down, automatic=True)
        self._definition(up, automatic=True)
        self._wallet(down, cyclos_id="11")
        pending = self._wallet(up, cyclos_id="22")
        cron = self.env.ref("lcc_cyclos_base.ir_cron_cyclos_sync_user_fields")
        self.env.cr.flush()
        before = self.env["ir.cron.trigger"].search_count([("cron_id", "=", cron.id)])
        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(unreachable=True)), patch(batch, 1):
            pending._cron_cyclos_sync_user_fields()
        self.assertTrue(pending.cyclos_user_sync_needed)
        self.assertEqual(self.env["ir.cron.trigger"].search_count([
            ("cron_id", "=", cron.id),
        ]), before)

    def test_apply_parks_automatic_entry_when_switch_is_off_after_build(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        currency = wallet.alt_currency_id
        plan = self._definition(currency, automatic=True)
        entry = plan._make_preview(wallet, automatic=True).entry_ids
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry._build()
        self.assertEqual(entry.state, "ready")
        plan.automatic = False
        with patch(REQUEST_PATH) as http:
            entry._apply()
        http.assert_not_called()
        self.assertEqual(entry.state, "ready")

    def test_send_marker_must_still_match_after_commit(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids

        def replaced_marker(record):
            record = record.log_id
            self.assertEqual(record.state, "sending")
            self.assertTrue(record.sending_token)
            record._workflow().sending_token = "replaced"
            return wallet.alt_currency_id

        with patch(REQUEST_PATH) as http, patch.object(
            type(entry), "_commit_sending", replaced_marker,
        ):
            entry._apply(durable=True)
        http.assert_not_called()

    def test_address_created_after_build_prevents_all_writes(self):
        currency = self._currency({
            "name": '"New"', "address.addressLine1": '"Street"',
            "address.city": '"Lyon"', "address.zip": '"69000"',
        })
        wallet = self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            self.assertEqual(plan.entry_ids.state, "ready")
            fake.addresses["77"] = [{"id": "5", "defaultAddress": True}]
            plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertFalse(plan.plan_id.entry_ids)
        self.assertFalse(self._writes(fake))

    def test_address_stripping_is_refused_when_protected(self):
        wallet = self._wallet(self._currency({"address.city": '"Lyon"'}), cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["region"] = "IDF"
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "refused")
        self.assertIn("address.region", entry.error)

    def test_address_stripping_is_listed_when_allowed(self):
        currency = self._currency({"address.city": '"Lyon"'})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["region"] = "IDF"
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._definition(currency, never_empty=False)
            entry = self._open_preview(plan).entry_ids
        line = entry.line_ids.filtered(lambda line: line.name == "address.region")
        self.assertEqual((line.action, line.cyclos_value), ("empty", "IDF"))
        self.assertFalse(line.expression)
        self.assertEqual(entry.requests[0]["entrypoint"], "/addresses/5")

    def test_no_address_update_does_not_strip_disabled_fields(self):
        wallet = self._wallet(self._currency({"address.city": '"Paris"'}), cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["region"] = "IDF"
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "unchanged")
        self.assertFalse(entry.line_ids or entry.requests)

    def test_write_timeout_freezes_uncertain_entry(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        with patch(REQUEST_PATH, side_effect=requests.exceptions.Timeout("timeout")):
            plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "uncertain")
        self.assertEqual(plan.entry_ids.accepted_count, 0)
        with self.assertRaises(UserError):
            plan.plan_id.unlink()

    def test_first_write_refusal_can_be_retried_on_a_copy(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        fake = self._remote()
        fake.refuse.add("77")
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            entry = plan.entry_ids
            plan.action_apply()
            self.assertEqual(entry.state, "refused")
            retry = self._open_preview(plan.plan_id.copy())
        self.assertEqual(plan.entry_ids, entry)
        self.assertEqual(entry.state, "refused")
        self.assertEqual(retry.entry_ids.state, "ready")

    def test_interrupted_sending_entry_is_not_replayed(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        entry = plan.entry_ids._log("sending", requests=plan.entry_ids.requests)
        with patch(REQUEST_PATH) as request:
            wallet._cron_cyclos_sync_user_fields()
        request.assert_not_called()
        self.assertEqual(entry.state, "uncertain")
        self.assertFalse(wallet.activity_ids)

    def test_numeric_coordinates_are_unchanged(self):
        currency = self._currency({
            "address.location.latitude": '"0.0"',
            "address.location.longitude": '"0.0"',
        })
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["location"] = {"latitude": 0, "longitude": 0}
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "unchanged")
        self.assertFalse(entry.line_ids or entry.requests)

    def test_group_scope_rechecked_after_refresh(self):
        currency = self._currency({"name": '"New"'})
        wallet = self._wallet(currency, cyclos_id="77")
        plan = self._definition(currency, wallet_domain=repr([("cyclos_group_id", "=", wallet.cyclos_group_id.id)]))
        fake = self._remote()
        fake.groups["77"] = PROFESSIONAL
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._open_preview(plan).entry_ids
        self.assertEqual(entry.state, "changed")
        self.assertEqual(len(fake.calls), 1)

    def test_empty_scope_does_not_create_entries(self):
        currency = self._currency({"name": '"New"'})
        self._wallet(currency)
        plan = self._definition(currency, wallet_domain="[('id', '=', False)]")
        with patch(REQUEST_PATH) as request:
            self.assertEqual(plan.action_preview()["tag"], "display_notification")
        request.assert_not_called()
        self.assertFalse(plan.entry_ids)

    def test_noop_plan_can_be_deleted(self):
        wallet = self._wallet(self._currency({"email": '"e"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            self.assertFalse(plan.can_apply or plan.plan_id.entry_ids)
        plan.plan_id.unlink()
        self.assertFalse(plan.exists())

    def test_connection_identity_changes_make_entries_stale(self):
        currency = self._currency({"name": '"New"'})
        wallet = self._wallet(currency, cyclos_id="77")
        for field in ("cyclos_server_login", "cyclos_server_principal_type"):
            with self.subTest(field=field), patch(REQUEST_PATH, side_effect=self._remote()):
                plan = self._plan(wallet, "cyclos_sync_user_fields")
                self.assertEqual(plan.entry_ids.state, "ready")
                currency[field] = "username"
                with patch(REQUEST_PATH) as request:
                    plan.action_apply()
                request.assert_not_called()
                self.assertEqual(plan.entry_ids.state, "changed")
                self.assertFalse(plan.plan_id.entry_ids)

    def test_automatic_switch_rechecked_after_queue_selection(self):
        first = self._currency({"name": '"New"'}, ident="first")
        second = self._currency({"name": '"New"'}, ident="second")
        self._definition(first, automatic=True)
        second_plan = self._definition(second, automatic=True)
        wallet = self._wallet(first, cyclos_id="77")
        other = self._wallet(second, cyclos_id="88")
        Entry = self.env["cyclos.user.sync.preview.wallet"]
        original = type(Entry)._build

        def turn_off_selected_currency(entry):
            second_plan.automatic = False
            return original(entry)

        with patch.object(type(Entry), "_build", turn_off_selected_currency), patch(
            REQUEST_PATH, side_effect=self._remote()
        ) as request:
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(any("/88/" in call.args[1] for call in request.call_args_list))
        self.assertFalse(Entry.search([("wallet_id", "=", other.id)]) or second_plan.entry_ids)
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_unreachable_currency_does_not_stop_a_reachable_one(self):
        down = self._currency({"name": '"New"'}, ident="down")
        up = self._currency({"name": '"New"'}, ident="up")
        self._definition(down, automatic=True)
        self._definition(up, automatic=True)
        self._wallet(down, cyclos_id="90")
        self._wallet(down, cyclos_id="91")
        wallet = self._wallet(up, cyclos_id="77")
        fake = self._remote()

        def http(method, url, **kwargs):
            if "/90/" in url or "/91/" in url:
                raise requests.ConnectionError("offline")
            return fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=http) as request:
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(sum("/9" in call.args[1] for call in request.call_args_list), 1)
        self.assertTrue(all(call.kwargs["timeout"] == 30 for call in request.call_args_list))
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_fresh_wallet_precedes_retries_with_small_batch(self):
        down = self._currency({"name": '"New"'}, ident="down")
        up = self._currency({"name": '"New"'}, ident="up")
        down_plan = self._definition(down, automatic=True, wallet_limit=1)
        self._definition(up, automatic=True)
        self._wallet(down, cyclos_id="90")
        self._wallet(down, cyclos_id="91")
        wallet = self._wallet(up, cyclos_id="77")
        fake = self._remote()

        def http(method, url, **kwargs):
            if "/90/" in url or "/91/" in url:
                raise requests.ConnectionError("offline")
            return fake(method, url, **kwargs)

        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=http) as request, patch(batch, 2):
            wallet._cron_cyclos_sync_user_fields()
            self.assertFalse(wallet.cyclos_user_sync_needed)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([call.args[1].split("/api")[1] for call in request.call_args_list
                          if "/9" in call.args[1]], ["/90/group", "/91/group"])
        self.assertFalse(down_plan.entry_ids)
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_domain_rejects_invalid_wallet_field(self):
        currency = self._currency()
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._definition(currency, wallet_domain="[('not_a_wallet_field', '=', True)]")

    def test_domain_limits_manual_plans_and_apply(self):
        currency = self._currency({"name": '"Changed"'})
        allowed = self._wallet(currency, cyclos_id="77")
        excluded = self._wallet(currency, cyclos_id="88")
        plan = self._definition(currency, wallet_domain="[('cyclos_id', '=', '77')]")
        with patch(REQUEST_PATH, side_effect=self._remote()) as request:
            preview = self._open_preview(plan)
            self.assertEqual(len(preview.entry_ids), 1)
            self.assertEqual(preview.entry_ids.wallet_id, allowed)
            plan.wallet_domain = "[('cyclos_id', '=', '88')]"
            request.reset_mock()
            preview.action_apply()
            request.assert_not_called()
        self.assertEqual(preview.entry_ids.state, "changed")
        self.assertFalse(plan.entry_ids)

    def test_auto_disabled_until_enabled_and_in_scope(self):
        currency = self._currency({"name": '"Changed"'})
        allowed = self._wallet(currency, cyclos_id="77")
        excluded = self._wallet(currency, cyclos_id="88")
        plan = self._definition(currency, wallet_domain="[('cyclos_id', '=', '77')]")
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            allowed._cron_cyclos_sync_user_fields()
            self.assertFalse(fake.calls)
            self.assertFalse(allowed.cyclos_user_sync_needed)
            plan.automatic = True
            allowed._cron_cyclos_sync_user_fields()
        self.assertFalse(allowed.cyclos_user_sync_needed)
        self.assertFalse(excluded.cyclos_user_sync_needed)
        self.assertEqual(len(fake.sent("put", "/users/77")), 1)

    def test_keep_empty_preserves_user_custom_address_and_position(self):
        currency = self._currency({
            "email": '""', "city": '""', "address.zip": '""',
            "address.location.latitude": '""', "address.location.longitude": '""',
            "name": '"New"', "address.city": '"Lyon"',
        })
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote({**CYCLOS_USER, "customValues": {"city": "Brest"}})
        position = {"latitude": 45.0, "longitude": 3.0}
        fake.address_edit["5"]["location"] = position
        fake.requirements["emailRequired"] = True
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        kept = plan.entry_ids.line_ids.filtered(lambda line: line.action == "keep")
        self.assertEqual(set(kept.mapped("name")), {
            "email", "city", "address.zip", "address.location.latitude",
            "address.location.longitude",
        })
        user, = fake.sent("put", "/users/77")
        address, = fake.sent("put", "/addresses/5")
        self.assertEqual((user["email"], user["customValues"]["city"]), ("e", "Brest"))
        self.assertEqual((address["zip"], address["location"]), ("75000", position))

    def test_only_kept_fields_send_nothing_and_mark_wallet_sent(self):
        wallet = self._wallet(self._currency({"email": '""'}), cyclos_id="77")
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            self.assertEqual(plan.entry_ids.line_ids.action, "keep")
            self.assertFalse(plan.can_apply)
            plan.plan_id.automatic = True
            wallet._cron_cyclos_sync_user_fields()
            self.assertFalse(plan.plan_id.entry_ids)
            self.assertEqual(wallet.cyclos_user_values_sent, plan.entry_ids.values_snapshot)
        self.assertFalse(self._writes(fake))
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_internal_cannot_read_plan_data(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        clerk = self.env["res.users"].create({"name": "Clerk", "login": "plan-clerk",
            "groups_id": [(6, 0, self.env.ref("base.group_user").ids)]})
        for record in (plan, plan.entry_ids, plan.entry_ids.line_ids):
            with self.subTest(model=record._name), self.assertRaises(AccessError):
                record.with_user(clerk).read()

    def test_unreachable_automatic_read_retries_without_logging(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        self._definition(wallet.alt_currency_id, automatic=True)
        Entry = self.env["cyclos.user.sync.entry"]
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(unreachable=True)):
            wallet._cron_cyclos_sync_user_fields()
            self.assertTrue(wallet.cyclos_user_sync_needed)
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(Entry.search([("wallet_id", "=", wallet.id)]))
        self.assertTrue(wallet.cyclos_user_sync_error)
        with patch(REQUEST_PATH, side_effect=self._remote()):
            wallet._cron_cyclos_sync_user_fields()
        entry = Entry.search([("wallet_id", "=", wallet.id)]).ensure_one()
        self.assertEqual(entry.state, "applied")

    def test_automatic_noop_does_not_keep_attempt(self):
        currency = self._currency({"email": '"e"'})
        running = self._definition(currency, automatic=True)
        wallet = self._wallet(currency, cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(wallet.cyclos_user_sync_needed)
        self.assertFalse(running.entry_ids)
        self.assertTrue(running.exists())

    def test_non_json_conflict_does_not_crash_apply(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        response = requests.Response()
        response.status_code = 409
        response._content = b"Not JSON"
        response.url = "https://cyclos.example.test/api/users/77"
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        with patch(REQUEST_PATH, return_value=response):
            plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "refused")

    def test_delete_unapplied_plan_but_preserve_applied_plan(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            disposable = self._plan(wallet, "cyclos_sync_user_fields")
            disposable.plan_id.unlink()
            self.assertFalse(disposable.exists())
            retained = self._plan(wallet, "cyclos_sync_user_fields")
            retained.action_apply()
            with self.assertRaises(UserError):
                retained.plan_id.unlink()
        self.assertTrue(retained.entry_ids.line_ids)

    def _plan(self, record, button):
        if record._name == "res.alt.currency":
            return self._bulk_preview(record)
        return self._preview_wallet(record).preview_id

    def _writes(self, cyclos):
        """Return recorded writes in the same format as a plan entry."""
        return [
            dict(method=m.upper(), entrypoint=url.split("/api", 1)[1],
                 data=json.loads(kw["data"]))
            for m, url, kw in cyclos.calls if m != "get"
        ]

    def _remote(self, user=None):
        return FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER if user is None else user},
            addresses={"77": [{"id": "5", "defaultAddress": True}]},
            address_edit={"5": {"city": "Paris", "zip": "75000", "version": 3}},
        )

    def test_build_only_reads_cyclos(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        self.assertEqual(plan.ready_count, 1)
        self.assertEqual({method for method, _, _ in cyclos.calls}, {"get"})

    def test_build_stores_differences_and_requests(self):
        wallet = self._wallet(self._currency({
            "name": "partner_id.name", "city": "partner_id.city",
            "email": "partner_id.street", "address.city": "partner_id.city",
            "other": "partner_id.street", "address.addressLine2": "partner_id.street",
        }), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._definition(wallet.alt_currency_id, never_empty=False)
            entry = self._open_preview(plan).entry_ids
        self.assertEqual({
            (line.name, line.cyclos_value or "", line.odoo_value or "", line.action)
            for line in entry.line_ids
        }, {("name", "n", "Holder", "replace"), ("city", "", "Nantes", "fill"),
            ("email", "e", "", "empty"), ("address.city", "Paris", "Nantes", "replace")})
        self.assertEqual([r["entrypoint"] for r in entry.requests], ["/users/77", "/addresses/5"])
        user, address = entry._request_data()
        self.assertNotIn("other", user["data"]["customValues"])
        self.assertNotIn("addressLine2", address["data"])

    def test_apply_sends_stored_requests(self):
        wallet = self._wallet(self._currency({"name": '"New"', "address.city": '"Lyon"'}),
                              cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        self.env.invalidate_all()
        stored = [request["body"] for request in plan.entry_ids.requests]
        with patch(REQUEST_PATH, side_effect=cyclos), patch.object(
            type(wallet), "_cyclos_prepare_user_fields", side_effect=AssertionError
        ):
            plan.action_apply()
        self.assertEqual([url.split("/api", 1)[1] for method, url, _ in cyclos.calls
                          if method != "get"], ["/users/77", "/addresses/5"])
        self.assertEqual([kw["data"] for m, _, kw in cyclos.calls if m != "get"], stored)

    def test_apply_updates_wallet_bookkeeping(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        wallet.write({"cyclos_user_values_refused": "{}", "cyclos_user_sync_error": "prior"})
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        self.assertEqual(plan.plan_id.entry_ids.state, "applied")
        self.assertEqual(wallet.cyclos_user_values_sent, plan.entry_ids.values_snapshot)
        self.assertFalse(wallet.cyclos_user_values_refused or wallet.cyclos_user_sync_error)

    def test_applied_entry_keeps_undo_data(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        plan = plan.plan_id
        line = plan.entry_ids.line_ids
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            retry = self._open_preview(plan)
        self.assertFalse(self._writes(fake))
        self.assertEqual(len(plan.entry_ids), 1)
        self.assertTrue(retry.entry_ids)
        self.assertEqual(line.entry_id.state, "applied")
        self.assertEqual(line.cyclos_value, "n")

    def test_unchanged_wallet_has_no_requests(self):
        currency = self._currency({"email": '"e"', "address.city": '"Paris"'})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            self.assertFalse(plan.entry_ids.line_ids or plan.entry_ids.requests)
            self.assertEqual(plan.entry_ids.state, "unchanged")
            plan.plan_id.automatic = True
            wallet._cron_cyclos_sync_user_fields()
            self.assertFalse(plan.plan_id.entry_ids)
            self.assertEqual(json.loads(wallet.cyclos_user_values_sent),
                             {"address.city": "Paris", "email": "e"})
        self.assertEqual(self._writes(cyclos), [])

    def test_local_staleness_and_rebuild(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            wallet.partner_id.name = "Changed holder"
            plan.action_apply()
            self.assertEqual(plan.entry_ids.state, "changed")
            self.assertFalse(plan.plan_id.entry_ids)
            self.assertEqual(self._writes(cyclos), [])
            retry = self._open_preview(plan.plan_id)
            self.assertEqual(retry.entry_ids.state, "ready")
            self.assertEqual(retry.entry_ids.line_ids.odoo_value, "Changed holder")

    def test_remote_user_and_address_staleness(self):
        for field in ("name", "address.city"):
            with self.subTest(field=field):
                currency = self._currency({field: '"Changed"'}, ident=field)
                wallet = self._wallet(
                    currency, cyclos_id="77", email=f"{field}@example.test"
                )
                cyclos = self._remote()
                conflict = requests.Response()
                conflict.status_code = 409
                conflict._content = b'{"code":"staleEntity"}'
                conflict.url = "https://cyclos.example.test/api"
                with patch(REQUEST_PATH, side_effect=cyclos) as request:
                    plan = self._plan(wallet, "cyclos_sync_user_fields")
                    self.assertEqual(plan.entry_ids.state, "ready")
                    request.side_effect = lambda method, *args, **kw: (
                        conflict if method == "put" else cyclos(method, *args, **kw)
                    )
                    plan.action_apply()
                self.assertEqual(plan.entry_ids.log_id.state, "refused")
                self.assertIn("changed since the preview", plan.entry_ids.error)
                self.assertFalse(wallet.cyclos_user_values_sent)

    def test_currency_plan_is_batched(self):
        currency = self._currency({"name": "partner_id.name"})
        wallets = self._wallet(currency, cyclos_id="77") | self._wallet(
            currency, cyclos_id="88"
        )
        for wallet in wallets:
            wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        cyclos = FakeCyclosUsers(edit_data=dict.fromkeys(("77", "88"), CYCLOS_USER))
        cron = wallets._cron_cyclos_sync_user_fields
        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=cyclos), patch(batch, 1):
            plan = self._plan(currency, "cyclos_sync_all_user_fields")
            self.assertEqual(cyclos.calls, [])
            self.assertEqual((plan.ready_count, len(plan.entry_ids)), (0, 2))
            cron()
            self.assertEqual(plan.ready_count, 1)
            cron()
            self.assertEqual(plan.ready_count, 2)
            self.assertEqual(self._writes(cyclos), [])
            plan.action_apply()
            self.assertEqual(self._writes(cyclos), [])
            cron()
            self.assertEqual(plan.plan_id.entry_ids.mapped("state"), ["applied"])
            cron()
            self.assertEqual(plan.plan_id.entry_ids.mapped("state"), ["applied", "applied"])
            self.assertEqual(len(self._writes(cyclos)), 2)

    def test_wallet_plan_logs_how_long_its_build_took(self):
        wallet = self._wallet(self._currency({"name": "partner_id.name"}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            with self.assertLogs(PLAN_LOGGER, "DEBUG") as logs:
                plan = self._plan(wallet, "cyclos_sync_user_fields").plan_id
        output = "\n".join(logs.output)
        self.assertRegex(
            output,
            rf"DEBUG:.*plan #{plan.id} \(export\): wallet {wallet.id} built in "
            r"\d+\.\d{3} s, state ready",
        )
        self.assertRegex(
            output,
            rf"INFO:.*plan #{plan.id} \(export\): all 1 entries built, "
            r"\d+\.\d s after its first Cyclos read \(ready: 1\)",
        )

    def test_queue_logs_each_run_and_the_plan_once_it_is_fully_built(self):
        currency = self._currency({"name": "partner_id.name"})
        wallets = self._wallet(currency, cyclos_id="77") | self._wallet(
            currency, cyclos_id="88"
        )
        cyclos = FakeCyclosUsers(edit_data=dict.fromkeys(("77", "88"), CYCLOS_USER))
        cron = wallets._cron_cyclos_sync_user_fields
        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=cyclos), patch(batch, 1):
            plan = self._bulk_preview(currency).plan_id
            with self.assertLogs(PLAN_LOGGER, "DEBUG") as first:
                cron()
            with self.assertLogs(PLAN_LOGGER, "DEBUG") as second:
                cron()
        run = r"INFO:.*Cyclos plans: built 1 entries in \d+\.\d s \(\d+\.\d\d s per entry\)"
        complete = rf"INFO:.*plan #{plan.id} \(export\): all 2 entries built, \d+\.\d s"
        self.assertRegex("\n".join(first.output), run)
        self.assertNotRegex("\n".join(first.output), complete)
        self.assertRegex("\n".join(second.output), run)
        self.assertRegex("\n".join(second.output), complete)

    def test_automatic_queue_logs_entry_and_pass_but_not_plan_completion(self):
        currency = self._currency({"name": "partner_id.name"})
        plan = self._definition(currency, automatic=True)
        wallet = self._wallet(currency, cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            with self.assertLogs(PLAN_LOGGER, "DEBUG") as logs:
                wallet._cron_cyclos_sync_user_fields()
        output = "\n".join(logs.output)
        self.assertEqual(plan.entry_ids.state, "applied")
        self.assertRegex(output, rf"DEBUG:.*plan #{plan.id} \(export\): wallet {wallet.id} built in ")
        self.assertRegex(output, r"INFO:.*Cyclos plans: built 1 entries in \d+\.\d s")
        self.assertNotRegex(output, rf"INFO:.*plan #{plan.id} \(export\): all \d+ entries built")
