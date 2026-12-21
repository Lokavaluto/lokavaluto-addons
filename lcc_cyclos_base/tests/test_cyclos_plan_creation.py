import json
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from lxml import etree
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import Form, new_test_user
from odoo.tools.safe_eval import safe_eval

from .common import FakeCyclosUsers, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase


class TestCyclosPlanCreation(CyclosUserFieldsCase):
    def setUp(self):
        super().setUp()
        self.Plan = self.env["cyclos.user.sync"]
        self.manager = new_test_user(self.env, login="plan-manager", groups=(
            "base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager"
        ))
        self.admin = self.env.ref("base.user_admin")
        self.admin.groups_id = [(4, self.env.ref("lcc_lokavaluto_app_connection.group_wallet_accounts_manager").id)]

    def test_new_requires_name_and_currency_and_defaults_mapping(self):
        first, second = self._currency(), self._currency(ident="currencyB")
        with patch(REQUEST_PATH) as http:
            form = Form(self.Plan)
            self.assertFalse(form.currency_id or form.mapping_id or form.automatic or form.drain)
            self.assertEqual((form.direction, form.wallet_domain, form.wallet_limit, form.sequence),
                             ("export", "[]", 50, 10))
            self.assertTrue(form.never_empty)
            form.name = "Export"
            with self.assertRaises(AssertionError):
                form.save()
            form.currency_id = first
            self.assertEqual(form.mapping_id, first.cyclos_user_mapping_id)
            form.currency_id = second
            self.assertEqual(form.mapping_id, second.cyclos_user_mapping_id)
            form.name = False
            with self.assertRaises(AssertionError):
                form.save()
            form.name = "Import preview"
            form.automatic = True
            form.direction = "import"
            self.assertFalse(form.automatic)
            form.mapping_id = second.cyclos_user_mapping_id.copy()
            form.wallet_domain = "[('id', '=', False)]"
            form.never_empty = False
            form.wallet_limit = 9
            plan = form.save()
            self.assertFalse(plan.entry_ids or plan.automatic or plan.never_empty)
            self.assertEqual((plan.direction, plan.wallet_limit, plan.mapping_id), ("import", 9, form.mapping_id))
            self.assertEqual(plan.wallet_domain, form.wallet_domain)
            saved = Form(plan)
            with self.assertRaises(AssertionError):
                saved.currency_id = first
            with self.assertRaises(AssertionError):
                saved.direction = "export"
            http.assert_not_called()

    def _check_imposed(self, context, currency, domain="[]", direction="export"):
        model = self.Plan.with_context(context)
        form = Form(model)
        self.assertEqual(form.currency_id, currency)
        self.assertEqual(form.mapping_id, currency.cyclos_user_mapping_id)
        self.assertEqual((form.wallet_domain, form.direction), (domain, direction))
        with self.assertRaises(AssertionError):
            form.currency_id = False
        form.name = "From selection"
        plan = form.save()
        self.assertEqual((plan.currency_id, plan.direction, plan.wallet_domain), (currency, direction, domain))

    def test_currency_button_and_currency_list_impose_currency(self):
        currency = self._currency()
        view = self.env.ref("lcc_cyclos_base.res_alt_currency_cyclos_view_form")
        arch = etree.fromstring(currency.get_view(view.id, "form")["arch"])
        action = self.env.ref("lcc_cyclos_base.action_cyclos_user_sync_new")
        self.assertEqual((action.res_model, action.view_mode, action.target), (self.Plan._name, "form", "current"))
        button, = arch.xpath("//button[@name=$name]", name=str(action.id))
        listing = self.env.ref("lcc_cyclos_base.action_cyclos_user_sync_currency_plans")
        with patch(REQUEST_PATH) as http:
            self._check_imposed(safe_eval(button.get("context"), {"id": currency.id}), currency)
            self._check_imposed(safe_eval(listing.context, {"active_id": currency.id}), currency)
        http.assert_not_called()

    def test_wallet_buttons_impose_currency_and_prefill_direction(self):
        wallet = self._wallet(self._currency())
        for direction, button in (("export", wallet.cyclos_sync_user_fields), ("import", wallet.cyclos_preview_import)):
            with self.subTest(direction=direction), patch(REQUEST_PATH) as http:
                action = button()
                self.assertEqual(action["res_model"], self.Plan._name)
                self._check_imposed(action["context"], wallet.alt_currency_id, repr([("id", "=", wallet.id)]), direction)
                http.assert_not_called()

    def test_wallet_list_action_validates_and_prefills_selection(self):
        action = self.env.ref("lcc_cyclos_base.action_cyclos_user_sync_wallets")
        self.assertEqual((action.binding_model_id.model, action.binding_view_types), ("res.partner.backend", "list"))
        currency = self._currency()
        first = self._wallet(currency, cyclos_id="77")
        second = self._wallet(currency, cyclos_id="88")
        other = self._wallet(self._currency(ident="currencyB"), cyclos_id="99")

        def open_selection(wallets):
            return action.with_context(active_model=wallets._name, active_ids=wallets.ids, active_id=first.id).run()

        with patch(REQUEST_PATH) as http:
            result = open_selection(first | second)
            self.assertEqual(result["res_model"], self.Plan._name)
            self._check_imposed(result["context"], currency, repr([("id", "in", (first | second).ids)]))
            http.assert_not_called()
        with self.assertRaisesRegex(UserError, "same currency"):
            open_selection(first | other)
        second.cyclos_id = False
        with self.assertRaisesRegex(UserError, "existing Cyclos user"):
            open_selection(first | second)
        second.cyclos_id = "88"
        second.type = False
        with self.assertRaisesRegex(UserError, "existing Cyclos user"):
            open_selection(first | second)

    def test_definition_only_for_both_roles(self):
        currency = self._currency()
        self._wallet(currency)
        for user in (self.admin, self.manager):
            model = self.Plan.with_user(user)
            values = {"currency_id": currency.id, "name": "Manual"}
            for key, value in (("entry_ids", [(0, 0, {"state": "failed"})]), ("line_ids", []),
                               ("activity_ids", []), ("message_ids", []), ("message_follower_ids", []),
                               ("last_attention_signature", "fake"), ("create_uid", user.id), ("copy_mapping", True)):
                with self.subTest(user=user.login, key=key), self.assertRaises(AccessError), self.cr.savepoint():
                    model.create(dict(values, **{key: value}))
            plan = model.with_context(default_entry_ids=[(0, 0, {"state": "failed"})],
                                      default_last_attention_signature="fake").create(values)
            self.assertFalse(plan.entry_ids or plan.last_attention_signature)
            self.assertEqual(plan.mapping_id, currency.cyclos_user_mapping_id)
            for override in ({"currency_id": currency.id}, {"direction": "import"}, {"entry_ids": []}):
                with self.assertRaises(AccessError), self.cr.savepoint():
                    plan.write(override)

    def test_invalid_definitions_rejected_before_creation(self):
        currency, other = self._currency(), self._currency(ident="currencyB")
        self._wallet(currency)
        non_cyclos = self._currency(ident="notCyclos")
        non_cyclos.engine = "foo"
        for user in (self.admin, self.manager):
            model = self.Plan.with_user(user)
            values = {"name": "Manual", "currency_id": currency.id}
            for override, reason in (({"name": False}, "name"), ({"name": "  "}, "name"),
                                     ({"currency_id": False}, "Cyclos currency"),
                                     ({"currency_id": non_cyclos.id}, "Cyclos currency"),
                                     ({"mapping_id": other.cyclos_user_mapping_id.id}, "belong to its currency"),
                                     ({"mapping_id": False}, "mapping"),
                                     ({"wallet_limit": 0}, "positive"),
                                     ({"wallet_domain": "[('not_a_field', '=', 1)]"}, "Invalid wallet"),
                                     ({"wallet_domain": "{}"}, "Invalid wallet")):
                with self.subTest(user=user.login, override=override), self.assertRaisesRegex(ValidationError, reason), self.cr.savepoint():
                    model.create({**values, **override})
            with self.assertRaises(ValidationError), self.cr.savepoint():
                model.with_context(default_currency_id=other.id).create(values)
        self.assertFalse(currency.cyclos_sync_plan_ids)

    def test_manager_can_save_one_wallet_from_new(self):
        currency = self._currency()
        wallet = self._wallet(currency, cyclos_id="77")
        self._wallet(currency, cyclos_id="88")
        form = Form(self.Plan.with_user(self.manager))
        form.name = "Manager plan"
        form.currency_id = currency
        form.wallet_domain = repr([("id", "=", wallet.id)])
        plan = form.save()
        self.assertEqual(plan.create_uid, self.manager)
        self.assertEqual(plan.mapping_id, currency.cyclos_user_mapping_id)
        self.assertFalse(plan.automatic)

    def test_creation_rights_and_automatic_export_only(self):
        currency = self._currency()
        first = self._wallet(currency, cyclos_id="77")
        manager = self.Plan.with_user(self.manager)
        values = {"currency_id": currency.id, "name": "Plan"}
        with self.assertRaisesRegex(AccessError, "administrators"):
            manager.create(dict(values, automatic=True))
        with self.assertRaises(AccessError):
            manager.with_context(default_automatic=True).create(values)
        manual = manager.create(values)
        self.assertEqual(manual.create_uid, self.manager)
        with self.assertRaisesRegex(AccessError, "administrators"):
            manual.action_copy_mapping()
        self._wallet(currency, cyclos_id="88")
        with self.assertRaises(AccessError):
            manager.create(values)
        with self.assertRaises(AccessError):
            manager.create(dict(values, wallet_domain="[('id', '=', False)]"))
        admin = self.Plan.with_user(self.admin)
        with self.assertRaisesRegex(ValidationError, "Only exports"):
            admin.create(dict(values, direction="import", automatic=True))
        self.assertTrue(admin.create(dict(values, automatic=True)).automatic)
        self.env["ir.rule"].create({
            "name": "Read-only wallet", "model_id": self.env["ir.model"]._get_id(first._name),
            "domain_force": repr([("id", "!=", first.id)]), "perm_read": False,
            "perm_write": True, "perm_create": False, "perm_unlink": False,
        })
        for model in (admin, manager):
            with self.assertRaises(AccessError):
                model.create(dict(values, wallet_domain=repr([("id", "=", first.id)])))

    def test_copy_mapping_creates_independent_lines_for_one_plan_only(self):
        currency = self._currency({"name": '"Updated"'})
        original = currency.cyclos_user_mapping_id
        plan = self.Plan.with_user(self.admin).create({"currency_id": currency.id, "name": "Original"})
        duplicate = plan.copy()
        with patch(REQUEST_PATH) as http:
            plan.action_copy_mapping()
        http.assert_not_called()
        self.assertEqual(duplicate.mapping_id, original)
        self.assertEqual(currency.cyclos_user_mapping_id, original)
        self.assertNotEqual(plan.mapping_id, original)
        self.assertEqual(plan.mapping_id.line_ids.mapped("value"), original.line_ids.mapped("value"))
        self.assertFalse(plan.mapping_id.line_ids & original.line_ids)

    def test_create_only_then_preview_inline_or_queued(self):
        currency = self._currency({"name": '"Updated"'})
        self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={n: {"name": "Old", "version": 2} for n in ("77", "88")})
        with patch(REQUEST_PATH, side_effect=fake):
            plan = self.Plan.create({"currency_id": currency.id, "name": "Manual"})
            self.assertFalse(fake.calls)
            self.assertEqual(self._open_preview(plan).entry_ids.state, "ready")
            self._wallet(currency, cyclos_id="88")
            call_count = len(fake.calls)
            bulk = self._open_preview(plan)
            self.assertEqual(bulk.entry_ids.mapped("state"), ["pending", "pending"])
            self.assertEqual(len(fake.calls), call_count)
            plan._process_queue(50)
        self.assertEqual(bulk.entry_ids.mapped("state"), ["ready", "ready"])
        self.assertFalse(fake.sent("put", "/users/77"))

    def test_empty_scope_keeps_definition_without_creating_preview(self):
        currency = self._currency()
        with patch(REQUEST_PATH) as http:
            plan = self.Plan.create({"currency_id": currency.id, "name": "Empty"})
            self.assertEqual(plan.action_preview()["tag"], "display_notification")
        http.assert_not_called()
        self.assertFalse(self.env["cyclos.user.sync.preview"].search([("plan_id", "=", plan.id)]))

    def test_creation_form_controls(self):
        self.assertNotIn("wallet_count", self.Plan._fields)
        view = self.env.ref("lcc_cyclos_base.cyclos_user_sync_view_form")
        for user in (self.manager, self.admin):
            arch = etree.fromstring(self.Plan.with_user(user).get_view(view.id, "form")["arch"])
            self.assertEqual(arch.get("create"), "1")
            self.assertTrue(arch.xpath("//h1/field[@name='name']"))
            self.assertEqual(bool(arch.xpath("//button[@name='action_copy_mapping']")), user == self.admin)
            for button in arch.xpath("//header/button"):
                self.assertIn(["id", "=", False], json.loads(button.get("modifiers"))["invisible"])

    def test_upgrade_preserves_unnamed_plan_display(self):
        currency = self._currency()
        old, named = self.Plan.create([{"currency_id": currency.id, "name": name} for name in ("Old", "Kept")])
        self.env.flush_all()
        self.cr.execute("ALTER TABLE cyclos_user_sync ALTER COLUMN name DROP NOT NULL")
        self.cr.execute("UPDATE cyclos_user_sync SET name = NULL WHERE id = %s", (old.id,))
        path = Path(__file__).resolve().parents[1] / "migrations/16.0.1.19.0/pre-migrate.py"
        run_path(str(path))["migrate"](self.cr, "16.0.1.18.0")
        self.env.invalidate_all()
        self.assertEqual((old.name, named.name), (f"Plan #{old.id}", "Kept"))
