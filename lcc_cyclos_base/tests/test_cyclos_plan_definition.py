import json
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from .common import REQUEST_PATH, FakeCyclosUsers
from .test_cyclos_user_fields import CyclosUserFieldsCase


@tagged("post_install", "-at_install")
class TestCyclosPlanDefinition(CyclosUserFieldsCase):
    def _plan(self, currency, **values):
        return self.env["cyclos.user.sync"]._workflow().create({
            "name": "Plan", "currency_id": currency.id, "mapping_id": currency.cyclos_user_mapping_id.id,
            **values,
        })

    def test_running_plans_merge_and_follow_domain(self):
        currency = self._currency({"city": "partner_id.city", "name": "partner_id.name"})
        wallet = self._wallet(currency)
        self.assertEqual(json.loads(wallet.cyclos_user_values), {})
        first = self._plan(currency, automatic=True, sequence=5)
        mapping = currency.cyclos_user_mapping_id.copy()
        mapping.line_ids.filtered(lambda line: line.name == "city").value = '"Override"'
        second = self._plan(currency, automatic=True, mapping_id=mapping.id,
                            wallet_domain="[('partner_id.zip', '=', '44000')]")
        self.env.cr.flush()
        self.assertEqual(json.loads(wallet.cyclos_user_values)["city"], "Nantes")
        wallet.partner_id.zip = "44000"
        self.assertEqual(json.loads(wallet.cyclos_user_values)["city"], "Override")
        self.assertEqual(wallet._cyclos_desired_values()[1], {"city": second, "name": second})
        wallet.partner_id.zip = False
        self.assertEqual(wallet._cyclos_desired_values()[1], {"city": first, "name": first})
        first.automatic = False
        self.assertEqual(json.loads(wallet.cyclos_user_values), {})

    def test_definition_permissions_and_automatic_export_only(self):
        currency = self._currency()
        plan = self._plan(currency)
        manager = new_test_user(self.env, login="definition-manager", groups=(
            "base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager"
        ))
        wallet = self._wallet(currency, cyclos_id="77")
        owned = self._definition(currency.with_user(manager), wallet_domain=repr([("id", "=", wallet.id)]))
        owned.name = "Manager's preview"
        self.assertEqual(owned.name, "Manager's preview")
        with self.assertRaises(AccessError):
            owned.automatic = True
        plan.write({"name": "Export", "automatic": True, "wallet_limit": 3})
        self.assertEqual((plan.display_name, plan.automatic, plan.wallet_limit), ("Export", True, 3))
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._plan(currency, direction="import", automatic=True)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            plan.wallet_domain = "[('missing_wallet_field', '=', True)]"

    def test_build_uses_current_domain_for_an_empty_plan(self):
        currency = self._currency({"name": "partner_id.name"})
        first = self._wallet(currency, cyclos_id="61")
        second = self._wallet(currency, cyclos_id="62")
        plan = self._plan(currency, wallet_domain=repr([("id", "in", (first | second).ids)]))
        with patch(REQUEST_PATH) as request:
            plan = self._open_preview(plan)
            request.assert_not_called()
        self.assertEqual(plan.entry_ids.wallet_id, first | second)
        self.assertEqual(plan.entry_ids.mapped("state"), ["pending", "pending"])

    def test_manual_snapshot_stales_after_mapping_edit(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": {"name": "Old", "version": 2}})
        with patch(REQUEST_PATH, side_effect=fake):
            entry = self._preview_wallet(wallet)
            self.assertEqual(entry.plan_id.mapping_id, currency.cyclos_user_mapping_id)
            self.assertEqual(entry.plan_id.wallet_domain, repr([("id", "=", wallet.id)]))
            self.assertEqual(entry.line_ids.source_plan_id, entry.plan_id)
            entry.plan_id.mapping_id.line_ids.value = '"Changed"'
            entry.preview_id.action_apply()
        self.assertEqual(entry.state, "changed")
        self.assertFalse(fake.sent("put", "/users/77"))

    def test_due_and_success_only_replace_desired_keys(self):
        currency = self._currency({"name": "partner_id.name"})
        wallet = self._wallet(currency, cyclos_id="77")
        self._plan(currency, automatic=True)
        wallet.cyclos_user_values_sent = json.dumps({"name": "Holder", "legacy": "keep"})
        self.assertFalse(wallet.cyclos_user_sync_needed)
        self.env.cr.flush()
        wallet.partner_id.name = "Changed"
        self.env.cr.flush()
        self.assertTrue(wallet.cyclos_user_sync_needed)
        fake = FakeCyclosUsers(edit_data={"77": {"name": "Old", "version": 2}})
        with patch(REQUEST_PATH, side_effect=fake):
            self.env["cyclos.user.sync"]._run_queue(50)
        self.assertEqual(json.loads(wallet.cyclos_user_values_sent), {"name": "Changed", "legacy": "keep"})

    def test_automatic_sources_protect_fields_and_changed_plan_stales_entry(self):
        currency = self._currency({"email": '\"\"'})
        wallet = self._wallet(currency, cyclos_id="77")
        first = self._plan(currency, automatic=True)
        other = currency.cyclos_user_mapping_id.copy()
        other.line_ids.name = "city"
        second = self._plan(currency, automatic=True, sequence=20, mapping_id=other.id, never_empty=False)
        entry = first._make_preview(wallet, automatic=True).entry_ids
        fake = FakeCyclosUsers(edit_data={"77": {"email": "old@example.test", "version": 2,
                                                  "customValues": {"city": "Lyon"}}})
        with patch(REQUEST_PATH, side_effect=fake):
            entry._build()
        self.assertEqual({line.name: (line.action, line.source_plan_id) for line in entry.line_ids},
                         {"email": ("keep", first), "city": ("empty", second)})
        second.automatic = False
        with patch(REQUEST_PATH) as http:
            entry._apply()
        http.assert_not_called()
        self.assertEqual(entry.state, "changed")
        self.assertFalse(entry.log_id)

    def test_covered_wallet_only_is_refused_for_import(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="71")
        second = self._wallet(currency, cyclos_id="72")
        running = self._plan(currency, automatic=True, wallet_domain=repr([("id", "=", first.id)]))
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(
                edit_data={"72": {"customValues": {"city": "Lyon"}}})) as http:
            rejected = self._preview_wallet(first, direction="import")
            http.assert_not_called()
            plan = self._preview_wallet(second, direction="import").preview_id
        self.assertEqual(rejected.state, "refused")
        self.assertEqual(plan.entry_ids.state, "ready")
        running.wallet_domain = repr([("id", "=", second.id)])
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "refused")

    def test_queue_plan_order_limits_one_send_and_drain(self):
        for drain in (False, True):
            currency = self._currency({"name": '"Changed"'}, ident=f"drain{drain}")
            wallets = [self._wallet(currency, cyclos_id=f"{int(drain)}{i}") for i in range(3)]
            second = self._plan(currency, automatic=True, sequence=20, wallet_limit=1, drain=drain)
            first = self._plan(currency, automatic=True, sequence=10, wallet_limit=1)
            fake = FakeCyclosUsers(edit_data={w.cyclos_id: {"name": "Old", "version": 2} for w in wallets})
            self.env.cr.flush()
            cron = self.env.ref("lcc_cyclos_base.ir_cron_cyclos_sync_user_fields")
            with patch(REQUEST_PATH, side_effect=fake), patch.object(type(cron), "_trigger") as wake:
                self.env["cyclos.user.sync"]._run_queue(50)
                self.assertEqual(bool(wake.called), drain)
            self.assertEqual(first.entry_ids.wallet_id, wallets[0])
            self.assertEqual(second.entry_ids.wallet_id, wallets[1])
            self.assertEqual([url.split("/users/")[1] for method, url, _ in fake.calls if method == "put"],
                             [wallets[0].cyclos_id, wallets[1].cyclos_id])
            first.automatic = second.automatic = False
