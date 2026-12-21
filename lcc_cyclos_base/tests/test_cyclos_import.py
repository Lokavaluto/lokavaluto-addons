from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import FakeCyclosUsers, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase


@tagged("post_install", "-at_install")
class TestCyclosImport(CyclosUserFieldsCase):
    """Manual imports use stored plans without writing to Cyclos."""

    def _plan(self, wallet, user, never_empty=True, **kwargs):
        fake = FakeCyclosUsers(edit_data={wallet.cyclos_id: user}, **kwargs)
        with patch(REQUEST_PATH, side_effect=fake):
            row = self._preview_wallet(wallet, direction="import", never_empty=never_empty)
        return row.preview_id, fake

    def _city_wallet(self):
        return self._wallet(self._currency({"city": "partner_id.city"}))

    def test_import_ignores_surrounding_whitespace(self):
        wallet = self._wallet(self._currency({"city": "partner_id.city"}), city="x ")
        preview, _fake = self._plan(wallet, {"customValues": {"city": "x"}})
        self.assertEqual(preview.entry_ids.state, "unchanged", preview.entry_ids.error)
        self.assertFalse(preview.line_ids or preview.entry_ids.odoo_writes or preview.can_apply)
        self.assertEqual(wallet.partner_id.city, "x ")

    def test_import_expressions_are_plain_destination_paths(self):
        wallet = self._wallet(self._currency({"city": "=partner_id.city", "username": "cyclos_login"}))
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}, "username": "new-login"})
        self.assertEqual({line.name: line.expression for line in plan.line_ids},
                         {"city": "partner_id.city", "username": "cyclos_login"})

    def test_address_import_preserves_stored_coordinates(self):
        wallet = self._city_wallet()
        contact = wallet.partner_id
        contact.write({"partner_latitude": 12.5, "partner_longitude": -3.25})
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual((contact.city, contact.partner_latitude, contact.partner_longitude),
                         ("Lyon", 12.5, -3.25))

    def test_website_is_normalized_before_preview(self):
        wallet = self._wallet(self._currency({"other": "partner_id.website"}))
        plan, _fake = self._plan(wallet, {"customValues": {"other": "example.org"}})
        planned = plan.entry_ids.odoo_writes[0]["value"]
        self.assertEqual(planned, "http://example.org")
        plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual(wallet.partner_id.website, planned)

    def test_unplanned_contact_hook_changes_are_rolled_back(self):
        wallet = self._city_wallet()
        contact = wallet.partner_id
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        write = type(contact).write

        def unexpected(records, vals):
            if records == contact and "city" in vals:
                vals = dict(vals, zip="12345")
            return write(records, vals)

        with patch.object(type(contact), "write", unexpected):
            plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual(plan.entry_ids.state, "refused")
        self.assertIn("zip", plan.entry_ids.error)
        self.assertEqual((contact.city, contact.zip), ("Nantes", False))

    def test_import_datetime_compares_utc_not_cyclos_date_spelling(self):
        wallet = self._city_wallet()
        field = SimpleNamespace(type="datetime")
        raw = "2026-11-18T00:00:00+01:00"
        converted = wallet._cyclos_import_value(wallet.partner_id, field, raw)
        self.assertEqual(converted, "2026-11-17 23:00:00")
        self.assertFalse(
            wallet._cyclos_import_matches(field, "2026-11-18 00:00:00", converted, "date", raw)
        )

    def test_import_never_invokes_name_inverse(self):
        wallet = self._wallet(self._currency({"name": "partner_id.name"}),
                              firstname="Jane", lastname="Doe")
        plan, _fake = self._plan(wallet, {"name": "New Person"})
        self.assertFalse(plan.can_apply)
        self.env.invalidate_all()
        self.assertEqual((wallet.partner_id.firstname, wallet.partner_id.lastname),
                         ("Jane", "Doe"))
        self.assertIn("name", plan.entry_ids.import_notes)

    def test_import_does_not_propagate_parent_address(self):
        wallet = self._city_wallet()
        parent = wallet.partner_id
        child = self.env["res.partner"].create({"name": "Child", "parent_id": parent.id})
        before = (parent.city, child.city)
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        self.assertFalse(plan.can_apply)
        self.env.invalidate_all()
        self.assertEqual((parent.city, child.city), before)
        self.assertIn("city", plan.entry_ids.import_notes)

    def test_new_child_after_preview_makes_address_import_stale(self):
        wallet = self._city_wallet()
        parent = wallet.partner_id
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        child = self.env["res.partner"].create({"name": "Child", "parent_id": parent.id})
        before = (parent.city, child.city)
        plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual((parent.city, child.city), before)
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertFalse(plan.plan_id.entry_ids)

    def test_auto_on_refuses_import_before_any_read(self):
        wallet = self._city_wallet()
        self._definition(wallet.alt_currency_id, automatic=True)
        plan, fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        self.assertEqual(plan.entry_ids.state, "refused")
        self.assertFalse(fake.calls)

    def test_auto_enabled_after_preview_refuses_apply(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        self._definition(wallet.alt_currency_id, automatic=True)
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "refused")
        self.assertEqual(wallet.partner_id.city, "Nantes")

    def test_absent_custom_field_is_not_an_erasure(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {}}, never_empty=False)
        self.assertFalse(plan.can_apply)
        self.env.invalidate_all()
        self.assertEqual(wallet.partner_id.city, "Nantes")
        self.assertIn("city", plan.entry_ids.import_notes)

    def test_absent_address_is_not_an_erasure(self):
        wallet = self._wallet(self._currency({"address.city": "partner_id.city"}))
        plan, _fake = self._plan(wallet, {}, never_empty=False)
        self.assertFalse(plan.can_apply)
        self.env.invalidate_all()
        self.assertEqual(wallet.partner_id.city, "Nantes")
        self.assertIn("address.city", plan.entry_ids.import_notes)

    def test_import_date_rejects_non_midnight(self):
        wallet = self._city_wallet()
        with self.assertRaises(ValueError):
            wallet._cyclos_import_value(wallet, SimpleNamespace(type="date"),
                                        "2026-11-18T12:00:00+01:00")

    def test_import_stores_rounded_coordinate(self):
        wallet = self._wallet(self._currency({
            "address.location.latitude": "partner_id.partner_latitude",
        }))
        plan, _fake = self._plan(
            wallet, {}, addresses={wallet.cyclos_id: [{"id": "5", "defaultAddress": True}]},
            address_edit={"5": {"location": {"latitude": 12.12345678}}},
        )
        self.assertEqual(plan.entry_ids.odoo_writes[0]["value"], 12.1234568)
        plan.action_apply()
        self.env.invalidate_all()
        self.assertEqual(wallet.partner_id.partner_latitude, 12.1234568)

    def test_declared_decimal_matches_text_destination(self):
        wallet = self._city_wallet()
        wallet.partner_id.city = "12.5"
        plan, _fake = self._plan(
            wallet, {"customValues": {"city": "12.50"}},
            requirements={"customFields": [{"internalName": "city", "type": "decimal"}]},
        )
        self.assertEqual(plan.entry_ids.state, "unchanged", plan.entry_ids.error)
        self.assertFalse(plan.entry_ids.error)
        self.assertFalse(plan.entry_ids.line_ids or plan.entry_ids.odoo_writes)
        changed, _fake = self._plan(
            wallet, {"customValues": {"city": "12.6"}},
            requirements={"customFields": [{"internalName": "city", "type": "decimal"}]},
        )
        self.assertEqual(changed.entry_ids.line_ids.name, "city")

    def test_import_apply_rechecks_connection(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        wallet.alt_currency_id.cyclos_server_login = "new-login"
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertFalse(plan.plan_id.entry_ids)
        self.assertEqual(wallet.partner_id.city, "Nantes")

    def test_personal_default_cannot_freeze_pending_entry(self):
        wallet = self._city_wallet()
        self.env["ir.default"].set("cyclos.user.sync.entry", "written_count", 23,
                                    user_id=self.env.uid)
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        self.assertEqual(plan.entry_ids.written_count, 0)

    def test_import_direction(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        self.assertEqual((plan.direction, plan.automatic), ("import", False))

    def test_eligibility_rejects_non_local_or_non_writable_values(self):
        currency = self._currency({
            "city": "=partner_id.city", "other": "cyclos_login",
            "up": "partner_id.city.upper()", "constant": '"text"',
            "foreign": "partner_id.country_id.code",
            "same_model": "partner_id.parent_id.city", "relation": "partner_id.country_id",
            "computed": "partner_id.display_name",
        })
        results = {line.name: line.cyclos_importability()
                   for line in currency.cyclos_user_mapping_id.line_ids}
        self.assertEqual({name for name, result in results.items() if result[0]},
                         {"city", "other"})
        self.assertTrue(all(result[1] for result in results.values() if not result[0]))

    def test_build_reads_user_and_default_address_without_writing(self):
        wallet = self._wallet(self._currency({"address.city": "partner_id.city"}))
        plan, fake = self._plan(
            wallet, {}, addresses={wallet.cyclos_id: [{"id": "5", "defaultAddress": True}]},
            address_edit={"5": {"city": "Lyon"}},
        )
        self.assertEqual([url.split("/api", 1)[1] for _, url, _ in fake.calls], [
            f"/{wallet.cyclos_id}/group", f"/users/{wallet.cyclos_id}/data-for-edit",
            f"/{wallet.cyclos_id}/addresses/list-data", "/addresses/5/data-for-edit",
        ])
        self.assertEqual({method for method, _, _ in fake.calls}, {"get"})
        self.assertEqual(wallet.partner_id.city, "Nantes")
        entry = plan.entry_ids.ensure_one()
        line = entry.line_ids.ensure_one()
        self.assertEqual((line.name, line.cyclos_value, line.odoo_value, line.action),
                         ("address.city", "Lyon", "Nantes", "replace"))
        self.assertEqual(entry.odoo_writes, [{"target": "contact", "field": "city",
                                             "before": "Nantes", "value": "Lyon"}])

    def test_invalid_value_refuses_entry(self):
        wallet = self._wallet(self._currency({"other": "partner_id.partner_latitude"}))
        plan, _fake = self._plan(wallet, {"customValues": {"other": "north"}})
        entry = plan.entry_ids
        self.assertEqual(entry.state, "refused")
        self.assertIn("other", entry.error)
        self.assertFalse(entry.odoo_writes)

    def test_scalar_conversions(self):
        wallet = self._city_wallet()
        cases = [
            ("char", "", False), ("text", "Cyclos", "Cyclos"),
            ("integer", "42", 42), ("float", "-1.25", -1.25),
            ("boolean", "true", True), ("boolean", "false", False),
            ("date", "2026-12-09T00:00:00+01:00", "2026-12-09"),
            ("datetime", "2026-12-09T00:00:00+01:00", "2026-12-08 23:00:00"),
            ("selection", "one", "one"),
        ]
        for kind, remote, expected in cases:
            with self.subTest(kind=kind, remote=remote):
                field = SimpleNamespace(type=kind, get_values=lambda env: ["one"])
                actual = wallet._cyclos_import_value(wallet, field, remote)
                self.assertEqual((type(actual), actual), (type(expected), expected))
        field = SimpleNamespace(type="selection", get_values=lambda env: ["one"])
        with self.assertRaises(ValueError):
            wallet._cyclos_import_value(wallet, field, "unknown")

    def test_no_position_matches_zero_coordinates(self):
        currency = self._currency({
            "address.location.latitude": "partner_id.partner_latitude",
            "address.location.longitude": "partner_id.partner_longitude",
        })
        wallet = self._wallet(currency, partner_latitude=0, partner_longitude=0)
        plan, _fake = self._plan(wallet, {})
        self.assertEqual(plan.entry_ids.state, "unchanged")
        self.assertFalse(plan.entry_ids.line_ids or plan.entry_ids.odoo_writes)

    def test_first_mapping_to_same_field_wins(self):
        wallet = self._wallet(self._currency({"city": "partner_id.city", "other": "partner_id.city"}))
        plan, _fake = self._plan(wallet, {"customValues": {"other": "Paris", "city": "Lyon"}})
        self.assertEqual(plan.entry_ids.line_ids.name, "city")
        self.assertIn("other", plan.import_notes)

    def test_bulk_preview_opens_plan_with_skipped_mappings(self):
        currency = self._currency({"city": "partner_id.city", "other": "partner_id.city",
                                   "constant": '"text"'})
        self._wallet(currency, cyclos_id="11")
        self._wallet(currency, cyclos_id="12")
        with patch(REQUEST_PATH) as http:
            plan = self._bulk_preview(currency.with_context(lang="en_US"), "import")
        http.assert_not_called()
        self.assertEqual(len(plan.entry_ids), 2)
        self.assertEqual(
            {note.split(" → ")[0] for note in plan.import_notes.splitlines()},
            {"constant", "other"},
        )

    def test_keep_does_not_empty_field(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": ""}})
        self.assertFalse(plan.can_apply)
        self.assertEqual(plan.entry_ids.line_ids.action, "keep")
        self.assertEqual(wallet.partner_id.city, "Nantes")

    def test_turning_protection_on_makes_empty_stale(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": ""}}, never_empty=False)
        self.assertEqual(plan.entry_ids.line_ids.action, "empty")
        plan.plan_id.never_empty = True
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertEqual(wallet.partner_id.city, "Nantes")

    def test_apply_rechecks_wallet_scope(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        plan.plan_id.wallet_domain = "[('id', '=', False)]"
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertEqual(wallet.partner_id.city, "Nantes")

    def test_preview_refuses_wallet_outside_scope(self):
        wallet = self._city_wallet()
        plan = self._definition(wallet.alt_currency_id, direction="import", wallet_domain="[('id', '=', False)]")
        with patch(REQUEST_PATH) as http:
            self.assertEqual(plan.action_preview()["tag"], "display_notification")
        http.assert_not_called()
        self.assertFalse(plan.entry_ids)

    def test_apply_groups_contact_fields_and_makes_no_http_calls(self):
        wallet = self._wallet(self._currency({"city": "partner_id.city", "other": "partner_id.website"}))
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon", "other": "https://example.test"}})
        contact = wallet.partner_id
        original = type(contact).write
        calls = []

        def capture(records, vals):
            if records == contact:
                calls.append(vals.copy())
            return original(records, vals)

        with patch(REQUEST_PATH) as http, patch.object(type(contact), "write", capture):
            plan.action_apply()
        http.assert_not_called()
        self.assertEqual(calls, [{
            "city": "Lyon", "website": "https://example.test",
            "partner_latitude": 0.0, "partner_longitude": 0.0,
        }])
        self.assertEqual(plan.entry_ids.state, "applied", plan.entry_ids.error)

    def test_stale_field_prevents_all_writes(self):
        wallet = self._wallet(self._currency({"other": "cyclos_login", "city": "partner_id.city"}))
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon", "other": "new"}})
        wallet.partner_id.city = "Paris"
        plan.action_apply()
        self.assertEqual(plan.entry_ids.state, "changed")
        self.assertFalse(plan.plan_id.entry_ids)
        self.assertEqual(wallet.cyclos_login, "868256")
        self.env.invalidate_all()
        self.assertEqual(wallet.cyclos_login, "868256")
        self.assertEqual(wallet.partner_id.city, "Paris")

    def test_second_wallet_of_holder_is_idempotent_or_stale(self):
        first = self._city_wallet()
        second = self._wallet(self._currency({"city": "partner_id.city"}, ident="B"),
                              cyclos_id="11")
        second.partner_id = first.partner_id
        same = {"customValues": {"city": "Lyon"}}
        winner, _ = self._plan(first, same)
        agreement, _ = self._plan(second, same)
        conflict, _ = self._plan(second, {"customValues": {"city": "Paris"}})
        winner.action_apply()
        agreement.action_apply()
        conflict.action_apply()
        self.assertEqual((agreement.entry_ids.state, agreement.entry_ids.written_count),
                         ("unchanged", 0))
        self.assertFalse(agreement.plan_id.entry_ids)
        self.assertEqual(conflict.entry_ids.state, "changed")
        self.assertEqual(first.partner_id.city, "Lyon")

    def test_caller_without_contact_write_cannot_import(self):
        currency = self._currency({"city": "partner_id.city", "other": "cyclos_login"})
        wallet = self._wallet(currency)
        groups = self.env.ref("base.group_user") | self.env.ref(
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager"
        )
        manager = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Importer", "login": "importer@example.test",
            "groups_id": [(6, 0, groups.ids)],
        })
        self.env["ir.rule"].create({
            "name": "Fixture contact is read-only",
            "model_id": self.env["ir.model"]._get_id("res.partner"),
            "domain_force": str([("id", "!=", wallet.partner_id.id)]),
            "perm_read": False, "perm_write": True, "perm_create": False,
            "perm_unlink": False,
        })
        remote = {"customValues": {"city": "Lyon", "other": "new"}}
        plan, _fake = self._plan(wallet.with_user(manager), remote)
        self.assertEqual(plan.entry_ids.state, "ready")
        plan.with_user(manager).action_apply()
        self.assertEqual(plan.entry_ids.state, "refused")
        self.assertEqual((wallet.cyclos_login, wallet.partner_id.city), ("868256", "Nantes"))

    def test_bulk_import_is_queued(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="11")
        second = self._wallet(currency, cyclos_id="12")
        fake = FakeCyclosUsers(edit_data={
            first.cyclos_id: {"customValues": {"city": "Lyon"}},
            second.cyclos_id: {"customValues": {"city": "Paris"}},
        })
        plan = self._bulk_preview(currency, "import")
        with patch(REQUEST_PATH, side_effect=fake):
            first._cron_cyclos_sync_user_fields()
        with patch(REQUEST_PATH) as http:
            plan.action_apply()
            self.assertEqual(first.partner_id.city, "Nantes")
            first._cron_cyclos_sync_user_fields()
        http.assert_not_called()
        self.assertEqual(first.partner_id.city, "Lyon")
        self.assertEqual(second.partner_id.city, "Paris")

    def test_bulk_import_respects_requesters_contact_write_rule(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="11")
        second = self._wallet(currency, cyclos_id="12")
        groups = self.env.ref("base.group_user") | self.env.ref("base.group_system")
        groups |= self.env.ref("base.group_partner_manager")
        groups |= self.env.ref("lcc_lokavaluto_app_connection.group_wallet_accounts_manager")
        creator, actor = self.env["res.users"].create([
            {"name": login, "login": login, "groups_id": [(6, 0, groups.ids)]}
            for login in ("preview-importer", "queue-importer")
        ])
        self.env["ir.rule"].create({
            "name": "Second contact cannot be written",
            "model_id": self.env["ir.model"]._get_id("res.partner"),
            "domain_force": str([("id", "!=", second.partner_id.id)]),
            "perm_read": False, "perm_write": True, "perm_create": False,
            "perm_unlink": False,
        })
        fake = FakeCyclosUsers(edit_data={wid: {"customValues": {"city": "Lyon"}}
                                         for wid in ("11", "12")})
        plan = self._bulk_preview(currency.with_user(creator), "import")
        with patch(REQUEST_PATH, side_effect=fake):
            first._cron_cyclos_sync_user_fields()
            with self.assertRaises(AccessError):
                plan.with_user(actor).action_apply()
            plan.action_apply()
            first._cron_cyclos_sync_user_fields()
        self.env.invalidate_all()
        self.assertEqual((first.partner_id.city, second.partner_id.city), ("Lyon", "Nantes"))
        self.assertEqual(plan.entry_ids.filtered(lambda e: e.wallet_id == second).state, "refused")

    def test_bulk_import_build_respects_creators_read_rule(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="11")
        second = self._wallet(currency, cyclos_id="12")
        groups = self.env.ref("base.group_user") | self.env.ref("base.group_system")
        groups |= self.env.ref("lcc_lokavaluto_app_connection.group_wallet_accounts_manager")
        creator = self.env["res.users"].create({
            "name": "Preview", "login": "limited-preview", "groups_id": [(6, 0, groups.ids)],
        })
        self.env["ir.rule"].create({
            "name": "Creator cannot read second contact",
            "model_id": self.env["ir.model"]._get_id("res.partner"),
            "domain_force": str([("id", "!=", second.partner_id.id)]),
            "perm_read": True, "perm_write": False, "perm_create": False,
            "perm_unlink": False,
        })
        plan = self._bulk_preview(currency.with_user(creator), "import")
        fake = FakeCyclosUsers(edit_data={wid: {"customValues": {"city": "Lyon"}}
                                         for wid in ("11", "12")})
        with patch(REQUEST_PATH, side_effect=fake):
            first._cron_cyclos_sync_user_fields()
        self.assertEqual(plan.entry_ids.filtered(lambda e: e.wallet_id == first).state, "ready")
        self.assertEqual(plan.entry_ids.filtered(lambda e: e.wallet_id == second).state, "refused")

    def test_bulk_apply_does_not_expand_selected_companies(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="11", company_id=self.env.company.id)
        other = self.env["res.company"].create({"name": "Other import company"})
        second = self._wallet(currency, cyclos_id="12", company_id=other.id)
        companies = [self.env.company.id, other.id]
        groups = self.env.ref("base.group_user") | self.env.ref("base.group_system")
        groups |= self.env.ref("base.group_partner_manager")
        groups |= self.env.ref("lcc_lokavaluto_app_connection.group_wallet_accounts_manager")
        actor = self.env["res.users"].create({
            "name": "Company importer", "login": "company-importer",
            "groups_id": [(6, 0, groups.ids)], "company_ids": [(6, 0, companies)],
            "company_id": companies[0],
        })
        self.env["ir.rule"].create({
            "name": "Selected contact companies only",
            "model_id": self.env["ir.model"]._get_id("res.partner"),
            "domain_force": "['|', ('company_id', '=', False), ('company_id', 'in', company_ids)]",
            "perm_read": True, "perm_write": True, "perm_create": False,
            "perm_unlink": False,
        })
        plan = self._bulk_preview(currency.with_user(actor).with_context(allowed_company_ids=companies), "import")
        fake = FakeCyclosUsers(edit_data={wid: {"customValues": {"city": "Lyon"}}
                                         for wid in ("11", "12")})
        with patch(REQUEST_PATH, side_effect=fake):
            first._cron_cyclos_sync_user_fields()
            self.assertEqual(plan.entry_ids.mapped("state"), ["ready", "ready"])
            plan.with_user(actor).with_context(allowed_company_ids=companies[:1]).action_apply()
            first._cron_cyclos_sync_user_fields()
        self.env.invalidate_all()
        self.assertEqual((first.partner_id.city, second.partner_id.city), ("Lyon", "Nantes"))
        self.assertEqual(plan.apply_company_ids, companies[:1])

    def test_queued_import_applies_when_cyclos_is_unreachable(self):
        currency = self._currency({"city": "partner_id.city"})
        first = self._wallet(currency, cyclos_id="11")
        second = self._wallet(currency, cyclos_id="12")
        plan = self._bulk_preview(currency, "import")
        fake = FakeCyclosUsers(edit_data={wid: {"customValues": {"city": "Lyon"}}
                                         for wid in ("11", "12")})
        with patch(REQUEST_PATH, side_effect=fake):
            first._cron_cyclos_sync_user_fields()
        export = self._bulk_preview(currency)
        plan.action_apply()
        offline = FakeCyclosUsers(unreachable=True)
        with patch(REQUEST_PATH, side_effect=offline):
            first._cron_cyclos_sync_user_fields()
        self.assertIn("failed", export.entry_ids.mapped("state"))
        self.assertEqual(len(offline.calls), 1)
        self.assertEqual((first.partner_id.city, second.partner_id.city), ("Lyon", "Lyon"))

    def test_rebuild_keeps_applied_import_undo_record(self):
        wallet = self._city_wallet()
        remote = {"customValues": {"city": "Lyon"}}
        plan, fake = self._plan(wallet, remote)
        plan.action_apply()
        plan = plan.plan_id
        entry = plan.entry_ids
        lines, writes = entry.line_ids, entry.odoo_writes
        with self.assertRaises(UserError):
            plan.unlink()
        with patch(REQUEST_PATH, side_effect=fake):
            retry = self._open_preview(plan)
        self.assertEqual(len(plan.entry_ids), 1)
        self.assertTrue(retry.entry_ids)
        self.assertEqual(entry.line_ids, lines)
        self.assertEqual(entry.odoo_writes, writes)

    def test_cron_is_quiet_after_import_when_disabled(self):
        wallet = self._city_wallet()
        plan, _fake = self._plan(wallet, {"customValues": {"city": "Lyon"}})
        with patch(REQUEST_PATH) as http:
            plan.action_apply()
            wallet._cron_cyclos_sync_user_fields()
        http.assert_not_called()

    def test_automatic_work_after_import_is_export(self):
        wallet = self._city_wallet()
        remote = {"customValues": {"city": "Lyon"}}
        plan, fake = self._plan(wallet, remote)
        plan.action_apply()
        self._definition(wallet.alt_currency_id, automatic=True)
        fake.calls.clear()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual({method for method, _, _ in fake.calls}, {"get"})
        self.assertFalse(wallet.cyclos_user_sync_needed)
        self.assertFalse(self.env["cyclos.user.sync"].search_count([
            ("automatic", "=", True), ("direction", "=", "import"),
        ]))
