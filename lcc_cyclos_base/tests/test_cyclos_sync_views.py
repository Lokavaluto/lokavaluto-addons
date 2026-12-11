import json
from unittest.mock import patch

from lxml import etree
from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.tools.safe_eval import safe_eval

from .common import FakeCyclosUsers, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase
from .test_cyclos_user_fields_sync import CYCLOS_USER


@tagged("post_install", "-at_install")
class TestCyclosSyncViews(CyclosUserFieldsCase):
    """The review screens show the stored workflow without granting access."""

    def _manager(self):
        return new_test_user(
            self.env,
            login="sync-view-manager",
            groups="base.group_user,lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
        )

    def test_views_load_read_only_for_both_roles(self):
        for user in (self._manager(), self.env.ref("base.user_admin")):
            for suffix in ("", ".entry", ".line"):
                model = self.env["cyclos.user.sync" + suffix].with_user(user)
                for kind in ("form", "tree", "search"):
                    with self.subTest(user=user.login, model=model._name, view=kind):
                        xmlid = model._name.replace(".", "_") + "_view_" + kind
                        view = self.env.ref("lcc_cyclos_base." + xmlid)
                        arch = etree.fromstring(model.get_view(view.id, kind)["arch"])
                        self.assertEqual(arch.tag, kind)
                        if kind != "search":
                            for flag in ("create", "edit", "delete"):
                                self.assertEqual(arch.get(flag), "0")
                        if kind == "form":
                            self.assertEqual(arch.get("duplicate"), "0")
                        if kind == "form" and not suffix:
                            for method in ("apply", "rebuild", "delete"):
                                button, = arch.xpath(f"//button[@name='action_{method}']")
                                self.assertIn(f"can_{method}", button.get("modifiers"))
                                self.assertEqual(bool(button.get("confirm")), method != "rebuild")

    def test_action_visibility_matches_workflow_states(self):
        currency = self._currency()
        first = self._wallet(currency, cyclos_id="77")
        second = self._wallet(currency, cyclos_id="88")
        plan = self.env["cyclos.user.sync"]._new_plan(currency, first | second, "manual")
        entry = plan.entry_ids[0]
        other = plan.entry_ids[1]
        for states, expected in (
            (("ready", "pending"), (False, True, True)),
            (("ready", "refused"), (True, True, True)),
            (("queued", "refused"), (False, False, True)),
            (("sending", "refused"), (False, False, False)),
            (("applied", "refused"), (False, True, True)),
            (("partial", "uncertain"), (False, True, False)),
        ):
            with self.subTest(states=states):
                entry._workflow().state, other._workflow().state = states
                self.assertEqual((plan.can_apply, plan.can_rebuild, plan.can_delete), expected)
        entry._workflow().write({"state": "applied", "accepted_count": 1})
        other._workflow().state = "stale"
        self.assertFalse(plan.can_delete)

    def test_stored_line_facets_follow_application(self):
        manager = self._manager()
        wallet = self._wallet(self._currency({"name": "partner_id.name"}), cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        Plan = self.env["cyclos.user.sync"].with_user(manager)
        with patch(REQUEST_PATH, side_effect=fake):
            action = wallet.with_user(manager).cyclos_sync_user_fields()
            plan = Plan.browse(action["res_id"])
            line = plan.line_ids.ensure_one()
            self.assertEqual(line.holder_id.id, wallet.partner_id.id)
            self.assertEqual(line.group_id.id, wallet.cyclos_group_id.id)
            self.assertEqual(line.plan_id, plan)
            self.assertEqual(line.entry_state, "ready")
            self.assertIn("PUT /users/77", line.entry_id.requests_text)
            plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual(line.entry_state, "applied")
        grouped = line.read_group([("id", "=", line.id)], ["entry_state"], ["entry_state"])
        self.assertEqual(grouped[0]["entry_state"], "applied")
        self.assertEqual((plan.built_count, plan.applied_count), (1, 1))

    def test_all_preview_buttons_open_created_form(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        self._wallet(currency, cyclos_id="88")
        fake = FakeCyclosUsers(edit_data={"77": {**CYCLOS_USER, "customValues": {"city": "Lyon"}}})
        Plan = self.env["cyclos.user.sync"]
        for record, button, direction, count in (
            (wallet, "cyclos_sync_user_fields", "export", 1),
            (wallet, "cyclos_preview_import", "import", 1),
            (currency, "cyclos_sync_all_user_fields", "export", 2),
            (currency, "cyclos_preview_import_all", "import", 2),
        ):
            with self.subTest(button=button), patch(REQUEST_PATH, side_effect=fake):
                before = Plan.search([])
                action = getattr(record, button)()
                plan = (Plan.search([]) - before).ensure_one()
                self.assertEqual(action["type"], "ir.actions.act_window")
                self.assertEqual(action["res_model"], Plan._name)
                self.assertEqual(action["res_id"], plan.id)
                self.assertEqual(action["views"][0][1], "form")
                self.assertEqual((plan.direction, plan.total_count), (direction, count))
                if direction == "import" and count == 1:
                    self.assertEqual(
                        json.loads(plan.entry_ids.odoo_writes_text), plan.entry_ids.odoo_writes
                    )

    def test_plan_buttons_name_the_direction_in_english_and_french(self):
        self.env["res.lang"]._activate_lang("fr_FR")
        self.env["ir.module.module"]._load_module_terms(["lcc_cyclos_base"], ["fr_FR"])
        to_cyclos = ("Create plan Odoo → Cyclos", "Créer plan Odoo → Cyclos")
        to_odoo = ("Create plan Cyclos → Odoo", "Créer plan Cyclos → Odoo")
        plans = ("Plans", "Plans")
        for model, form, buttons in (
            ("res.alt.currency", "res_alt_currency_view_form", {
                "cyclos_sync_all_user_fields": to_cyclos,
                "cyclos_preview_import_all": to_odoo,
                self._action_id("action_cyclos_user_sync_currency_plans"): plans,
            }),
            ("res.partner.backend", "wallet_form_view", {
                "cyclos_sync_user_fields": to_cyclos,
                "cyclos_preview_import": to_odoo,
                self._action_id("action_cyclos_user_sync_wallet_entries"): plans,
            }),
        ):
            view = self.env.ref("lcc_lokavaluto_app_connection." + form)
            for index, lang in enumerate(("en_US", "fr_FR")):
                records = self.env[model].with_user(self.env.ref("base.user_admin"))
                arch = etree.fromstring(
                    records.with_context(lang=lang).get_view(view.id, "form")["arch"]
                )
                for name, labels in buttons.items():
                    with self.subTest(model=model, lang=lang, button=name):
                        button, = arch.xpath(f"//button[@name='{name}']")
                        self.assertEqual(button.get("string"), labels[index])

    def _action_id(self, name):
        """Return the button name Odoo gives a window action in a view."""
        return str(self.env.ref("lcc_cyclos_base." + name).id)

    def test_summary_separates_unchanged_users_from_unbuilt_and_error_entries(self):
        currency = self._currency()
        states = ("ready", "ready", "pending", "refused", "stale", "failed", "partial", "uncertain")
        wallets = self.env["res.partner.backend"]
        for number in range(len(states)):
            wallets |= self._wallet(currency, cyclos_id=str(number + 70))
        plan = self.env["cyclos.user.sync"]._new_plan(currency, wallets, "manual")
        for entry, state in zip(plan.entry_ids, states):
            entry._workflow().state = state
        changing = plan.entry_ids[0]
        changing._workflow().line_ids = [
            fields.Command.create({"name": action, "action": action})
            for action in ("fill", "replace", "empty", "keep")
        ]
        self.assertEqual((plan.total_count, plan.built_count, plan.applied_count), (8, 7, 0))
        self.assertEqual((plan.changed_user_count, plan.unchanged_user_count), (1, 1))
        self.assertEqual(changing.change_count, 3)
        for key in ("fill", "replace", "empty", "keep", *states[3:]):
            with self.subTest(counter=key):
                self.assertEqual(plan[f"{key}_count"], 1)

    def test_menu_lists_only_managers_own_plans(self):
        manager = self._manager()
        currency = self._currency()
        wallet = self._wallet(currency)
        Plan = self.env["cyclos.user.sync"]
        own = Plan.with_user(manager)._new_plan(currency, wallet, "manual")
        foreign = Plan._new_plan(currency, wallet, "manual")
        menu = self.env.ref("lcc_cyclos_base.menu_cyclos_user_sync")
        for user, expected in ((manager, own), (self.env.ref("base.user_admin"), own | foreign)):
            menus = self.env["ir.ui.menu"].with_user(user)._visible_menu_ids()
            self.assertIn(menu.id, menus)
            action = menu.action.with_user(user)
            self.assertEqual(action.res_model, Plan._name)
            domain = safe_eval(action.domain or "[]") + [("currency_id", "=", currency.id)]
            self.assertEqual(set(Plan.with_user(user).search(domain).ids), set(expected.ids))
