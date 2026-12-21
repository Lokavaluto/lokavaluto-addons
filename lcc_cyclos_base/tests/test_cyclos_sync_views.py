import json
from unittest.mock import patch

from lxml import etree
from odoo import fields
from odoo.exceptions import AccessError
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

    def _review_views(self, user, lang, forms_only=False):
        for prefix, kinds in (
            ("cyclos_user_sync", ("form", "tree", "search")),
            ("cyclos_user_sync_preview", ("form",)),
            ("cyclos_user_sync_entry", ("form", "tree", "search")),
            ("cyclos_user_sync_line", ("form", "tree", "search")),
            ("cyclos_user_mapping", ("form", "tree", "search")),
        ):
            for kind in ("form",) if forms_only else kinds:
                xmlid = f"lcc_cyclos_base.{prefix}_view_{kind}"
                view = self.env.ref(xmlid)
                model = self.env[view.model].with_user(user).with_context(lang=lang)
                yield xmlid, model, etree.fromstring(model.get_view(view.id, kind)["arch"])

    def _displayed_fields(self, model, arch):
        """Follow relational fields into their embedded subviews."""
        for node in arch:
            if "oe_chatter" in (node.get("class") or "").split():
                continue  ## Standard Odoo chatter widgets are not labeled form fields.
            if node.tag != "field":
                yield from self._displayed_fields(model, node)
                continue
            name = node.get("name")
            modifiers = json.loads(node.get("modifiers", "{}"))
            if modifiers.get("invisible") is True or modifiers.get("column_invisible") is True:
                continue
            metadata = model.fields_get([name], attributes=["help", "string", "selection", "relation"])[name]
            yield (model._name, name), metadata
            if metadata.get("relation"):
                for subview in node:
                    if subview.tag in ("tree", "form", "kanban"):
                        yield from self._displayed_fields(model.env[metadata["relation"]], subview)

    def test_review_form_fields_have_help_for_both_roles(self):
        for user in (self._manager(), self.env.ref("base.user_admin")):
            for view, model, arch in self._review_views(user, "en_US", forms_only=True):
                for (field_model, name), metadata in self._displayed_fields(model, arch):
                    with self.subTest(role=user.login, view=view, model=field_model, field=name):
                        self.assertTrue((metadata.get("help") or "").strip(), f"{field_model}.{name}: no help")

    def test_review_strings_are_translated_in_french(self):
        self.env["res.lang"]._activate_lang("fr_FR")
        self.env["ir.module.module"]._load_module_terms(["lcc_cyclos_base"], ["fr_FR"])
        ## These labels have identical spelling in English and French.
        same_in_french = {"Action", "Plan", "Plans", "Total", "Version"}

        def translated(label, source, french):
            with self.subTest(label=label, source=source):
                self.assertTrue(french and french.strip())
                if source not in same_in_french:
                    self.assertNotEqual(source, french, f"Untranslated: {source}")

        for user in (self._manager(), self.env.ref("base.user_admin")):
            french = {v: (m, a) for v, m, a in self._review_views(user, "fr_FR")}
            for view, model, arch in self._review_views(user, "en_US"):
                fr_model, fr_arch = french[view]
                fr_fields = dict(self._displayed_fields(fr_model, fr_arch))
                for key, metadata in dict(self._displayed_fields(model, arch)).items():
                    for attr in ("string", "help"):
                        if metadata.get(attr):
                            translated((key, attr), metadata[attr], fr_fields[key].get(attr))
                    for value, label in metadata.get("selection", []):
                        translated((key, value), label, dict(fr_fields[key]["selection"]).get(value))
                for node in arch.iter():
                    fr_node = fr_arch.xpath(arch.getroottree().getpath(node))[0]
                    for attr in ("string", "confirm", "sum", "placeholder", "title"):
                        if node.get(attr):
                            translated((view, node.tag, attr), node.get(attr), fr_node.get(attr))
        for xmlid in (
            "menu_cyclos_user_sync", "menu_cyclos_user_mapping",
            "action_cyclos_user_sync", "action_cyclos_user_sync_currency_plans",
            "action_cyclos_user_sync_entry", "action_cyclos_user_sync_wallet_entries",
            "action_cyclos_user_sync_line", "action_cyclos_user_sync_plan_lines",
            "action_cyclos_user_mapping", "action_cyclos_user_sync_new", "action_cyclos_user_sync_wallets",
            "action_cyclos_sync_duplicate",
        ):
            record = self.env.ref(f"lcc_cyclos_base.{xmlid}")
            translated(xmlid, record.with_context(lang="en_US").name, record.with_context(lang="fr_FR").name)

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
                                enabled = not suffix and (flag in ("create", "delete") or kind == "form")
                                self.assertEqual(arch.get(flag), str(int(enabled)))
                        if kind == "form":
                            self.assertEqual(arch.get("duplicate"), "0" if suffix else "1")
                        if kind == "form" and not suffix:
                            self.assertFalse(arch.xpath("//button[@name='action_delete']"))
                            bars = arch.xpath("//header/field[@name='state'][@widget='statusbar']")
                            self.assertFalse(bars or arch.xpath("//button[@name='action_apply' or @name='action_rebuild']"))
                            self.assertEqual(len(arch.xpath("//header/button[@name='action_preview']")), 1)

    def test_plan_list_shows_whether_each_plan_is_automatic(self):
        view = self.env.ref("lcc_cyclos_base.cyclos_user_sync_view_tree")
        Plan = self.env["cyclos.user.sync"].with_user(self.env.ref("base.user_admin"))
        arch = etree.fromstring(Plan.get_view(view.id, "tree")["arch"])
        column, = arch.xpath("//field[@name='automatic']")
        self.assertFalse(json.loads(column.get("modifiers", "{}")).get("column_invisible"))

    def test_plan_form_gives_the_domain_the_full_width(self):
        view = self.env.ref("lcc_cyclos_base.cyclos_user_sync_view_form")
        for user in (self._manager(), self.env.ref("base.user_admin")):
            with self.subTest(user=user.login):
                Plan = self.env["cyclos.user.sync"].with_user(user)
                arch = etree.fromstring(Plan.get_view(view.id, "form")["arch"])
                self.assertTrue(arch.xpath("//div[hasclass('oe_title')]//field[@name='name']"))
                domain, = arch.xpath("//field[@name='wallet_domain']")
                ## Directly in a group of the sheet: not squeezed into one of two columns.
                self.assertEqual([node.tag for node in domain.iterancestors()][:2], ["group", "sheet"])
                self.assertFalse(arch.xpath("//field[@name='wallet_limit'][@attrs]"))
                for name in ("sequence", "drain"):
                    field, = arch.xpath(f"//field[@name='{name}']")
                    modifiers = json.loads(field.get("modifiers"))
                    self.assertEqual(modifiers.get("invisible"), [["automatic", "=", False]])
                for button in arch.xpath("//button[@name='action_attention_entries' or @name='action_blocked_wallets']"):
                    self.assertEqual(button.getparent().tag, "header")

    def test_currency_shows_watched_fields_only_with_a_running_plan(self):
        currency = self._currency()
        self.assertFalse(currency.cyclos_sync_running)
        plan = self._definition(currency, automatic=True)
        self.assertTrue(currency.cyclos_sync_running)
        plan.write({"automatic": False})
        self.assertFalse(currency.cyclos_sync_running)
        view = self.env.ref("lcc_cyclos_base.res_alt_currency_cyclos_view_form")
        arch = etree.fromstring(self.env["res.alt.currency"].get_view(view.id, "form")["arch"])
        paths, = arch.xpath("//field[@name='cyclos_user_paths']")
        group = next(paths.iterancestors("group"))
        self.assertEqual(json.loads(group.get("modifiers")).get("invisible"), [["cyclos_sync_running", "=", False]])
        note, = arch.xpath("//div[hasclass('o_cyclos_no_running_plan')]")
        self.assertEqual(json.loads(note.get("modifiers")).get("invisible"), [["cyclos_sync_running", "=", True]])

    def test_currency_opens_its_synchronization_journal(self):
        currency, other = self._currency(), self._currency(ident="currencyB")
        own = self._definition(currency)
        for plan, uid in ((own, "71"), (self._definition(other), "72")):
            self.env["cyclos.user.sync.entry"]._workflow().create({
                "plan_id": plan.id, "wallet_id": self._wallet(plan.currency_id, cyclos_id=uid).id, "state": "failed",
            })
        action = currency.action_cyclos_sync_journal()
        self.assertEqual(action["res_model"], "cyclos.user.sync.entry")
        self.assertIn(currency.name, action["display_name"])
        self.assertEqual(self.env[action["res_model"]].search(action["domain"]), own.entry_ids)
        view = self.env.ref("lcc_cyclos_base.res_alt_currency_cyclos_view_form")
        arch = etree.fromstring(self.env["res.alt.currency"].get_view(view.id, "form")["arch"])
        self.assertTrue(arch.xpath("//button[@name='action_cyclos_sync_journal']"))
        tree = self.env.ref("lcc_cyclos_base.cyclos_user_sync_entry_view_tree")
        tree_arch = etree.fromstring(self.env["cyclos.user.sync.entry"].get_view(tree.id, "tree")["arch"])
        self.assertEqual(tree_arch.get("default_order"), "id desc")
        self.assertTrue(tree_arch.xpath("//field[@name='create_date']"))

    def test_currency_journal_button_counts_only_visible_attempts(self):
        currency = self._currency()
        manager = self._manager()
        admin = self.env.ref("base.user_admin")
        clerk = new_test_user(self.env, login="journal-clerk", groups="base.group_user")
        own = self._definition(currency.with_user(manager))
        other = self._definition(currency)
        Entry = self.env["cyclos.user.sync.entry"]
        Entry._workflow().create([{"plan_id": plan.id, "state": "failed"} for plan in (own, own, other)])
        view = self.env.ref("lcc_cyclos_base.res_alt_currency_cyclos_view_form")
        for user, expected in ((admin, 3), (manager, 2), (clerk, None)):
            with self.subTest(user=user.login):
                record = currency.with_user(user)
                arch = etree.fromstring(record.get_view(view.id, "form")["arch"])
                buttons = arch.xpath("//div[@name='button_box']/button[@name='action_cyclos_sync_journal']")
                if expected is None:
                    self.assertFalse(buttons)
                    continue
                self.assertEqual(len(buttons), 1)
                field, = buttons[0].xpath("field[@widget='statinfo']")
                self.assertEqual(record[field.get("name")], expected)
                action = record.action_cyclos_sync_journal()
                self.assertEqual(Entry.with_user(user).search_count(action["domain"]), expected)

    def test_journal_search_uses_field_details(self):
        currency = self._currency()
        plan = self._definition(currency)
        Entry = self.env["cyclos.user.sync.entry"]
        first, second = Entry._workflow().create([{
            "plan_id": plan.id, "state": "applied",
            "line_ids": [fields.Command.create({"name": name, "expression": source, "action": "fill"})],
        } for name, source in (("address.city", "partner_id.city"), ("other", "partner_id.website"))])
        action = currency.action_cyclos_sync_journal()
        view = self.env.ref("lcc_cyclos_base.cyclos_user_sync_entry_view_search")
        arch = etree.fromstring(Entry.get_view(view.id, "search")["arch"])
        self.assertTrue(arch.xpath("./field[@name='holder_id']"))
        groups = {safe_eval(node.get("context"))["group_by"] for node in arch.xpath("./group/filter")}
        self.assertTrue({"plan_id", "state", "holder_id"} <= groups)
        for label, term, expected in (("Cyclos field", "ADDRESS.", first), ("Odoo expression", "WEBSITE", second)):
            nodes = arch.xpath("./field[@string=$label]", label=label)
            self.assertEqual(len(nodes), 1, label)
            domain = safe_eval(nodes[0].get("filter_domain"), {"self": term})
            self.assertEqual(Entry.search(action["domain"] + domain), expected)

    def test_action_visibility_matches_workflow_states(self):
        currency = self._currency()
        first = self._wallet(currency, cyclos_id="77")
        second = self._wallet(currency, cyclos_id="88")
        plan = self._bulk_preview(currency)
        entry = plan.entry_ids[0]
        other = plan.entry_ids[1]
        for states, expected in (
            (("ready", "pending"), False),
            (("ready", "refused"), True),
            (("unchanged", "missing"), True),
            (("unchanged", "failed"), False),
        ):
            with self.subTest(states=states):
                entry._workflow().state, other._workflow().state = states
                plan._workflow().state = "reading" if "pending" in states else "ready"
                self.assertEqual(plan.can_apply, expected)
        entry._workflow().state = "ready"
        for state in ("applying", "done", "reading"):
            plan._workflow().state = state
            self.assertFalse(plan.can_apply)
        arch = etree.fromstring(self.env.ref("lcc_cyclos_base.cyclos_user_sync_preview_view_form").arch_db)
        button, = arch.xpath("//button[@name='action_apply']")
        self.assertIn("can_apply", button.get("attrs"))
        self.assertTrue(button.get("confirm"))

    def test_expression_in_field_change_lists_and_search(self):
        for suffix in ("line_view_tree", "line_view_search", "entry_view_form", "view_form"):
            view = self.env.ref(f"lcc_cyclos_base.cyclos_user_sync_{suffix}")
            arch = etree.fromstring(view.arch_db)
            root = "//field[@name='line_ids']/tree" if suffix.endswith("form") else "."
            self.assertTrue(arch.xpath(root + "/field[@name='name']/following-sibling::field[1][@name='expression']"),
                            suffix)

    def test_stored_line_facets_follow_application(self):
        manager = self._manager()
        wallet = self._wallet(self._currency({"name": "partner_id.name"}), cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        with patch(REQUEST_PATH, side_effect=fake):
            row = self._preview_wallet(wallet.with_user(manager))
            plan = row.plan_id
            self.assertEqual(row.state, "ready")
            self.assertFalse(plan.line_ids)
            row.preview_id.action_apply()
            line = plan.line_ids.ensure_one()
            self.assertEqual(line.holder_id.id, wallet.partner_id.id)
            self.assertEqual(line.group_id.id, wallet.cyclos_group_id.id)
            self.assertEqual(line.plan_id, plan)
            self.assertIn("PUT /users/77", line.entry_id.requests_text)
        self.env.invalidate_all()
        self.assertEqual(line.entry_state, "applied")
        grouped = line.read_group([("id", "=", line.id)], ["entry_state"], ["entry_state"])
        self.assertEqual(grouped[0]["entry_state"], "applied")
        self.assertEqual(row.log_id, plan.entry_ids)

    def test_all_preview_buttons_open_created_form(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        self._wallet(currency, cyclos_id="88")
        fake = FakeCyclosUsers(edit_data={"77": {**CYCLOS_USER, "customValues": {"city": "Lyon"}}})
        Plan = self.env["cyclos.user.sync"]
        for record, button, direction, count in (
            (wallet, "cyclos_sync_user_fields", "export", 1),
            (wallet, "cyclos_preview_import", "import", 1),
        ):
            with self.subTest(button=button), patch(REQUEST_PATH, side_effect=fake):
                before = Plan.search([])
                action = getattr(record, button)()
                self.assertEqual(Plan.search([]), before)
                self.assertEqual(action["type"], "ir.actions.act_window")
                self.assertEqual(action["res_model"], Plan._name)
                self.assertEqual(action["view_mode"], "form")
                plan = Plan.with_context(action["context"]).create({"name": "Test"})
                preview = self._open_preview(plan)
                self.assertEqual((plan.direction, len(preview.entry_ids)), (direction, count))
                if direction == "import" and count == 1:
                    preview.action_apply()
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
                self._action_id("action_cyclos_user_mapping"): ("Mappings", "Correspondances"),
                self._action_id("action_cyclos_user_sync_currency_plans"): plans,
            }),
            ("res.partner.backend", "wallet_form_view", {
                "cyclos_sync_user_fields": to_cyclos,
                "cyclos_preview_import": to_odoo,
                self._action_id("action_cyclos_user_sync_wallet_entries"): ("Cyclos journal", "Journal Cyclos"),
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

    def test_duplicate_menu_action_opens_one_form_or_a_list_of_copies(self):
        currency = self._currency()
        wallet = self._wallet(currency)
        Plan = self.env["cyclos.user.sync"]
        done = self._definition(currency, name="Finished", automatic=True)
        draft = self._definition(currency, name="Original")
        action = self.env.ref("lcc_cyclos_base.action_cyclos_sync_duplicate")
        self.assertEqual(action.binding_model_id.model, Plan._name)
        self.assertEqual(action.binding_view_types, "list")

        def duplicate(records, user):
            return action.with_user(user).with_context(
                active_model=Plan._name, active_ids=records.ids, active_id=records[0].id,
            ).run()

        admin = self.env.ref("base.user_admin")
        admin.groups_id = [fields.Command.link(
            self.env.ref("lcc_lokavaluto_app_connection.group_wallet_accounts_manager").id
        )]
        single = duplicate(done, admin)
        self.assertEqual(single["views"][0][1], "form")
        copied = Plan.browse(single["res_id"])
        self.assertEqual(copied.name, "Finished (copy)")
        self.assertEqual(copied.mapping_id, done.mapping_id)
        self.assertFalse(copied.automatic)
        self.assertFalse(copied.entry_ids)

        before = Plan.search([])
        bulk = duplicate(done | draft, admin)
        copies = Plan.search([]) - before
        self.assertEqual(bulk["views"][0][1], "tree")
        self.assertEqual(Plan.search(bulk["domain"]), copies)
        self.assertCountEqual(copies.mapped("name"), ["Finished (copy)", "Original (copy)"])
        self.assertFalse(any(copies.mapped("automatic")))
        self.assertFalse(copies.entry_ids)
        with self.assertRaises(AccessError), self.cr.savepoint():
            duplicate(done, self._manager())
        self.assertEqual(Plan.search([]) - before, copies)

    def test_summary_separates_unchanged_users_from_unbuilt_and_error_entries(self):
        currency = self._currency()
        states = ("ready", "unchanged", "pending", "refused", "changed", "failed", "missing")
        wallets = self.env["res.partner.backend"]
        for number in range(len(states)):
            wallets |= self._wallet(currency, cyclos_id=str(number + 70))
        plan = self._bulk_preview(currency)
        for entry, state in zip(plan.entry_ids, states):
            entry._workflow().state = state
        changing = plan.entry_ids[0]
        changing._workflow().line_ids = [
            fields.Command.create({"name": action, "action": action})
            for action in ("fill", "replace", "empty", "keep")
        ]
        self.assertEqual((len(plan.entry_ids), plan.pending_count), (7, 1))
        self.assertEqual((plan.ready_count, plan.unchanged_count), (1, 1))
        self.assertEqual(changing.change_count, 3)
        for key in ("fill", "replace", "empty", "keep", *states[3:]):
            with self.subTest(counter=key):
                self.assertEqual(plan[f"{key}_count"], 1)

    def test_menu_lists_only_managers_own_plans(self):
        manager = self._manager()
        currency = self._currency()
        wallet = self._wallet(currency)
        Plan = self.env["cyclos.user.sync"]
        own = self._definition(currency.with_user(manager))
        foreign = self._definition(currency)
        menu = self.env.ref("lcc_cyclos_base.menu_cyclos_user_sync")
        for user, expected in ((manager, own), (self.env.ref("base.user_admin"), own | foreign)):
            menus = self.env["ir.ui.menu"].with_user(user)._visible_menu_ids()
            self.assertIn(menu.id, menus)
            action = menu.action.with_user(user)
            self.assertEqual(action.res_model, Plan._name)
            domain = safe_eval(action.domain or "[]") + [("currency_id", "=", currency.id)]
            self.assertEqual(set(Plan.with_user(user).search(domain).ids), set(expected.ids))
