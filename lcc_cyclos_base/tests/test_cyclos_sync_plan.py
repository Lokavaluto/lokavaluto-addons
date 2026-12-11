import json
from unittest.mock import patch

import requests
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import FakeCyclosUsers, PROFESSIONAL, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase
from .test_cyclos_user_fields_sync import CYCLOS_USER


@tagged("post_install", "-at_install")
class TestCyclosSyncPlan(CyclosUserFieldsCase):
    """Stored previews, replay, and automatic retries of Cyclos plans."""

    def test_decimal_format_does_not_trigger_export(self):
        wallet = self._wallet(self._currency({"other": '"12.5"'}), cyclos_id="77")
        fake = self._remote({**CYCLOS_USER, "customValues": {"other": "12.50"}})
        fake.requirements["customFields"] = [{"internalName": "other", "type": "decimal"}]
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "ready", entry.error)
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
        self.assertEqual(plan.entry_ids.state, "stale")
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

    def test_only_fresh_applied_export_clears_uncertain_block(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            old = self._plan(wallet, "cyclos_sync_user_fields")
        currency.cyclos_user_sync_auto = True

        def timeout(method, url, **kwargs):
            if method == "put":
                raise requests.Timeout("write result unknown")
            return fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=timeout):
            wallet._cron_cyclos_sync_user_fields()
        with patch(REQUEST_PATH, side_effect=fake):
            old.action_apply()
        self.assertEqual(old.entry_ids.state, "applied")
        wallet.partner_id.name = "Changed after old plan"
        with patch(REQUEST_PATH) as http:
            wallet._cron_cyclos_sync_user_fields()
        http.assert_not_called()
        with patch(REQUEST_PATH, side_effect=fake):
            old.action_rebuild()
            old.action_apply()
        wallet.partner_id.name = "Changed after fresh plan"
        with patch(REQUEST_PATH, side_effect=fake) as http:
            wallet._cron_cyclos_sync_user_fields()
        self.assertTrue(http.called)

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

    def test_uncertain_automatic_attempt_blocks_next_run(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        wallet.alt_currency_id.cyclos_user_sync_auto = True
        fake = self._remote()

        def timeout_write(method, url, **kwargs):
            if method == "put":
                raise requests.Timeout("write result unknown")
            return fake(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=timeout_write):
            wallet._cron_cyclos_sync_user_fields()
        entries = self.env["cyclos.user.sync.entry"].search([("wallet_id", "=", wallet.id)])
        self.assertEqual(entries.state, "uncertain")
        with patch(REQUEST_PATH) as http:
            wallet._cron_cyclos_sync_user_fields()
        http.assert_not_called()
        self.assertEqual(self.env["cyclos.user.sync.entry"].search([
            ("wallet_id", "=", wallet.id),
        ]), entries)

    def test_queue_wakes_for_other_currency_after_failure(self):
        down = self._currency({"name": '"New"'}, ident="down")
        up = self._currency({"name": '"New"'}, ident="up")
        (down | up).cyclos_user_sync_auto = True
        self._wallet(down, cyclos_id="11")
        pending = self._wallet(up, cyclos_id="22")
        cron = self.env.ref("lcc_cyclos_base.ir_cron_cyclos_sync_user_fields")
        self.env.flush_all()
        before = self.env["ir.cron.trigger"].search_count([("cron_id", "=", cron.id)])
        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(unreachable=True)), patch(batch, 1):
            pending._cron_cyclos_sync_user_fields()
        self.assertTrue(pending.cyclos_user_sync_needed)
        self.assertGreater(self.env["ir.cron.trigger"].search_count([
            ("cron_id", "=", cron.id),
        ]), before)

    def test_apply_parks_automatic_entry_when_switch_is_off_after_build(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        currency = wallet.alt_currency_id
        currency.cyclos_user_sync_auto = True
        plan = self.env["cyclos.user.sync"]._new_plan(currency, wallet, "automatic")
        entry = plan.entry_ids
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry._build()
        self.assertEqual(entry.state, "ready")
        currency.cyclos_user_sync_auto = False
        with patch(REQUEST_PATH) as http:
            entry._apply()
        http.assert_not_called()
        self.assertEqual(entry.state, "ready")

    def test_send_marker_must_still_match_after_commit(self):
        wallet = self._wallet(self._currency({"name": '"Lyon"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids

        def replaced_marker(record):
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
        self.assertEqual(plan.entry_ids.state, "stale")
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
        currency.cyclos_user_sync_never_empty = False
        wallet = self._wallet(currency, cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["region"] = "IDF"
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        line = entry.line_ids.filtered(lambda line: line.name == "address.region")
        self.assertEqual((line.action, line.cyclos_value), ("empty", "IDF"))
        self.assertEqual(entry.requests[0]["entrypoint"], "/addresses/5")

    def test_no_address_update_does_not_strip_disabled_fields(self):
        wallet = self._wallet(self._currency({"address.city": '"Paris"'}), cyclos_id="77")
        fake = self._remote()
        fake.address_edit["5"]["region"] = "IDF"
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "ready")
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
            plan.action_delete()

    def test_first_write_refusal_can_be_rebuilt_in_place(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        fake = self._remote()
        fake.refuse.add("77")
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            entry = plan.entry_ids
            plan.action_apply()
            self.assertEqual(entry.state, "refused")
            plan.action_rebuild()
        self.assertEqual(plan.entry_ids, entry)
        self.assertEqual(entry.state, "ready")

    def test_interrupted_sending_entry_is_not_replayed(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
        entry = plan.entry_ids
        entry._workflow().state = "sending"
        with patch(REQUEST_PATH) as request:
            wallet._cron_cyclos_sync_user_fields()
        request.assert_not_called()
        self.assertEqual(entry.state, "uncertain")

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
        self.assertEqual(entry.state, "ready")
        self.assertFalse(entry.line_ids or entry.requests)

    def test_group_scope_rechecked_after_refresh(self):
        currency = self._currency({"name": '"New"'})
        wallet = self._wallet(currency, cyclos_id="77")
        currency.cyclos_user_sync_domain = repr([("cyclos_group_id", "=", wallet.cyclos_group_id.id)])
        fake = self._remote()
        fake.groups["77"] = PROFESSIONAL
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
        self.assertEqual(entry.state, "stale")
        self.assertEqual(len(fake.calls), 1)

    def test_empty_scope_does_not_create_plan(self):
        currency = self._currency({"name": '"New"'})
        self._wallet(currency)
        currency.cyclos_user_sync_domain = "[('id', '=', False)]"
        with patch(REQUEST_PATH) as request:
            result = currency.cyclos_sync_all_user_fields()
        request.assert_not_called()
        self.assertEqual(result["params"]["type"], "warning")
        self.assertFalse(self.env["cyclos.user.sync"].search_count([("currency_id", "=", currency.id)]))

    def test_noop_plan_can_be_deleted(self):
        wallet = self._wallet(self._currency({"email": '"e"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        self.assertTrue(plan.action_delete())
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
                self.assertEqual(plan.entry_ids.state, "stale")

    def test_automatic_switch_rechecked_after_queue_selection(self):
        first = self._currency({"name": '"New"'}, ident="first")
        second = self._currency({"name": '"New"'}, ident="second")
        (first | second).cyclos_user_sync_auto = True
        wallet = self._wallet(first, cyclos_id="77")
        other = self._wallet(second, cyclos_id="88")
        Entry = self.env["cyclos.user.sync.entry"]
        original = type(Entry)._build

        def turn_off_selected_currency(entry):
            second.cyclos_user_sync_auto = False
            return original(entry)

        with patch.object(type(Entry), "_build", turn_off_selected_currency), patch(
            REQUEST_PATH, side_effect=self._remote()
        ) as request:
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(any("/88/" in call.args[1] for call in request.call_args_list))
        self.assertEqual(Entry.search([("wallet_id", "=", other.id)]).state, "pending")
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_unreachable_currency_does_not_stop_a_reachable_one(self):
        down = self._currency({"name": '"New"'}, ident="down")
        up = self._currency({"name": '"New"'}, ident="up")
        (down | up).cyclos_user_sync_auto = True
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
        (down | up).cyclos_user_sync_auto = True
        self._wallet(down, cyclos_id="90")
        self._wallet(down, cyclos_id="91")
        wallet = self._wallet(up, cyclos_id="77")
        fake = self._remote()

        def http(method, url, **kwargs):
            if "/90/" in url or "/91/" in url:
                raise requests.ConnectionError("offline")
            return fake(method, url, **kwargs)

        batch = "odoo.addons.lcc_cyclos_base.models.wallet.CYCLOS_USER_SYNC_BATCH"
        with patch(REQUEST_PATH, side_effect=http), patch(batch, 2):
            wallet._cron_cyclos_sync_user_fields()
            self.assertTrue(wallet.cyclos_user_sync_needed)
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_domain_rejects_invalid_wallet_field(self):
        currency = self._currency()
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            currency.cyclos_user_sync_domain = "[('not_a_wallet_field', '=', True)]"

    def test_domain_limits_manual_plans_and_apply(self):
        currency = self._currency({"name": '"Changed"'})
        allowed = self._wallet(currency, cyclos_id="77")
        excluded = self._wallet(currency, cyclos_id="88")
        currency.cyclos_user_sync_domain = "[('cyclos_id', '=', '77')]"
        with patch(REQUEST_PATH, side_effect=self._remote()) as request:
            plans = self.env["cyclos.user.sync"]
            before = plans.search([])
            with self.assertRaisesRegex(UserError, "scope"):
                excluded.cyclos_sync_user_fields()
            request.assert_not_called()
            self.assertEqual(plans.search([]), before)
            notification = currency.with_context(lang="en_US").cyclos_sync_all_user_fields()
            self.assertIn("1 of 2", notification["params"]["message"])
            plan = (plans.search([]) - before).ensure_one()
            self.assertEqual(plan.entry_ids.wallet_id, allowed)
            currency.cyclos_user_sync_domain = "[('cyclos_id', '=', '88')]"
            request.reset_mock()
            plan.action_apply()
            request.assert_not_called()
        self.assertEqual(plan.entry_ids.state, "stale")

    def test_auto_disabled_until_enabled_and_in_scope(self):
        currency = self._currency({"name": '"Changed"'})
        allowed = self._wallet(currency, cyclos_id="77")
        excluded = self._wallet(currency, cyclos_id="88")
        currency.cyclos_user_sync_domain = "[('cyclos_id', '=', '77')]"
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            allowed._cron_cyclos_sync_user_fields()
            self.assertFalse(fake.calls)
            self.assertTrue(allowed.cyclos_user_sync_needed)
            currency.cyclos_user_sync_auto = True
            allowed._cron_cyclos_sync_user_fields()
        self.assertFalse(allowed.cyclos_user_sync_needed)
        self.assertTrue(excluded.cyclos_user_sync_needed)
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
            plan.action_apply()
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

    def test_unreachable_automatic_entry_is_reused(self):
        wallet = self._wallet(self._currency({"name": '"Changed"'}), cyclos_id="77")
        wallet.alt_currency_id.cyclos_user_sync_auto = True
        Entry = self.env["cyclos.user.sync.entry"]
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(unreachable=True)):
            wallet._cron_cyclos_sync_user_fields()
            entry = Entry.search([("wallet_id", "=", wallet.id)]).ensure_one()
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(Entry.search([("wallet_id", "=", wallet.id)]), entry)
        self.assertEqual(entry.state, "failed")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(entry.state, "applied")

    def test_automatic_noop_does_not_keep_plan(self):
        currency = self._currency({"email": '"e"'})
        currency.cyclos_user_sync_auto = True
        wallet = self._wallet(currency, cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            wallet._cron_cyclos_sync_user_fields()
        self.assertFalse(wallet.cyclos_user_sync_needed)
        self.assertFalse(self.env["cyclos.user.sync"].search_count([("currency_id", "=", currency.id)]))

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
            disposable.action_delete()
            self.assertFalse(disposable.exists())
            retained = self._plan(wallet, "cyclos_sync_user_fields")
            retained.action_apply()
            with self.assertRaises(UserError):
                retained.action_delete()
        self.assertTrue(retained.entry_ids.line_ids)

    def _plan(self, record, button):
        """Return the one plan created by the preview button."""
        plans = self.env["cyclos.user.sync"]
        before = plans.search([])
        notification = getattr(record, button)()
        self.assertEqual(notification["tag"], "display_notification")
        return (plans.search([]) - before).ensure_one()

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
        self.assertEqual(plan.built_count, 1)
        self.assertEqual({method for method, _, _ in cyclos.calls}, {"get"})

    def test_build_stores_differences_and_requests(self):
        wallet = self._wallet(self._currency({
            "name": "partner_id.name", "city": "partner_id.city",
            "email": "partner_id.street", "address.city": "partner_id.city",
            "other": "partner_id.street", "address.addressLine2": "partner_id.street",
        }), cyclos_id="77")
        wallet.alt_currency_id.cyclos_user_sync_never_empty = False
        with patch(REQUEST_PATH, side_effect=self._remote()):
            entry = self._plan(wallet, "cyclos_sync_user_fields").entry_ids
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
        self.assertEqual(plan.applied_count, 1)
        self.assertEqual(wallet.cyclos_user_values_sent, plan.entry_ids.values_snapshot)
        self.assertFalse(wallet.cyclos_user_values_refused or wallet.cyclos_user_sync_error)

    def test_applied_entry_keeps_undo_data(self):
        wallet = self._wallet(self._currency({"name": '"New"'}), cyclos_id="77")
        with patch(REQUEST_PATH, side_effect=self._remote()):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            plan.action_apply()
        line = plan.entry_ids.line_ids
        fake = self._remote()
        with patch(REQUEST_PATH, side_effect=fake):
            plan.action_rebuild()
        self.assertFalse(self._writes(fake))
        self.assertEqual(len(plan.entry_ids), 2)
        self.assertEqual(line.entry_id.state, "applied")
        self.assertEqual(line.cyclos_value, "n")

    def test_unchanged_wallet_has_no_requests(self):
        currency = self._currency({"email": '"e"', "address.city": '"Paris"'})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            self.assertFalse(plan.entry_ids.line_ids or plan.entry_ids.requests)
            plan.action_apply()
            self.assertEqual(plan.entry_ids.state, "applied")
            self.assertEqual(wallet.cyclos_user_values_sent, wallet.cyclos_user_values)
        self.assertEqual(self._writes(cyclos), [])

    def test_local_staleness_and_rebuild(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = self._remote()
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._plan(wallet, "cyclos_sync_user_fields")
            wallet.partner_id.name = "Changed holder"
            plan.action_apply()
            self.assertEqual(plan.entry_ids.state, "stale")
            self.assertEqual(self._writes(cyclos), [])
            plan.action_rebuild()
            self.assertEqual(plan.entry_ids.state, "ready")
            self.assertEqual(plan.entry_ids.line_ids.odoo_value, "Changed holder")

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
                self.assertEqual(plan.entry_ids.state, "stale")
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
            self.assertEqual((plan.built_count, plan.total_count), (0, 2))
            cron()
            self.assertEqual(plan.built_count, 1)
            cron()
            self.assertEqual(plan.built_count, 2)
            self.assertEqual(self._writes(cyclos), [])
            plan.action_apply()
            self.assertEqual(self._writes(cyclos), [])
            cron()
            self.assertEqual(plan.applied_count, 1)
            cron()
            self.assertEqual(plan.applied_count, 2)
            self.assertEqual(len(self._writes(cyclos)), 2)
