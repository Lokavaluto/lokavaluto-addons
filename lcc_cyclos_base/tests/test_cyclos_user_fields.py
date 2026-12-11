from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase

from .common import (
    MEMBERS,
    PROFESSIONAL,
    REQUEST_PATH,
    FakeCyclosUsers,
    add_group_rule,
)

class CyclosUserFieldsCase(TransactionCase):
    """Currencies with a Cyclos user field mapping, and their wallets."""

    def _currency(self, mapping=None, ident="currencyA"):
        unit_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        currency = self.env["res.alt.currency"].create(
            {
                "name": f"Currency {ident}",
                "ident": ident,
                "active": True,
                "engine": "cyclos",
                "currency_unit_product_id": unit_product.id,
                "cyclos_server_url": "https://cyclos.example.test/api",
                "cyclos_server_login": "611424",
                "cyclos_server_password": "secret",
                "cyclos_web_url": "https://cyclos.example.test",
            }
        )
        currency.cyclos_user_mapping_id.line_ids = [Command.clear()] + [
            Command.create({"name": name, "value": value})
            for name, value in (mapping or {}).items()
        ]
        add_group_rule(currency)
        return currency

    def _wallet(self, currency, cyclos_id="1234", **partner_values):
        partner = self.env["res.partner"].create(
            {
                "name": "Holder",
                "email": f"holder-{cyclos_id}@example.test",
                "city": "Nantes",
                **partner_values,
            }
        )
        return self.env["res.partner.backend"].create(
            {
                "name": f"cyclos:{cyclos_id}",
                "type": "cyclos",
                "alt_currency_id": currency.id,
                "partner_id": partner.id,
                "cyclos_id": cyclos_id,
                "cyclos_login": "868256",
                "cyclos_status": "active",
                "cyclos_group_id": currency._cyclos_group(MEMBERS).id,
            }
        )

    def _open_preview(self, plan):
        action = plan.action_preview()
        self.assertEqual(action["res_model"], "cyclos.user.sync.preview")
        return plan.env[action["res_model"]].browse(action["res_id"]).ensure_one()

    def _preview_wallet(self, wallet, **values):
        plan = self._definition(wallet.alt_currency_id, wallet_domain=repr([("id", "=", wallet.id)]), **values)
        return self._open_preview(plan).entry_ids.ensure_one()

    def _definition(self, currency, **values):
        return self.env["cyclos.user.sync"].with_env(currency.env)._workflow().create({
            "name": "Plan", "currency_id": currency.id, "mapping_id": currency.cyclos_user_mapping_id.id, **values,
        }).with_env(currency.env)

    def _bulk_preview(self, currency, direction="export"):
        return self._open_preview(self._definition(currency, direction=direction))



class TestCyclosUserFields(CyclosUserFieldsCase):
    """Fields of Cyclos users computed in Odoo from a mapping on the currency."""

    def _values(self, mapping, **partner_values):
        currency = self._currency(mapping)
        wallet = self._wallet(currency, **partner_values)
        return currency._cyclos_user_values(wallet)

    ## Evaluation rules (those of the connector's ``MappingProxy``)

    def test_value_naming_a_wallet_field_gives_that_field(self):
        self.assertEqual(self._values({"login": "cyclos_login"}), {"login": "868256"})

    def test_value_is_otherwise_python_with_wallet_fields_as_names(self):
        self.assertEqual(
            self._values({"city": "partner_id.city", "sum": "1 + 2", "s": '"x"'}),
            {"city": "Nantes", "sum": "3", "s": "x"},
        )

    def test_equal_sign_forces_python(self):
        self.assertEqual(self._values({"login": "=cyclos_login + '!'"}), {"login": "868256!"})

    def test_record_names_the_wallet(self):
        self.assertEqual(
            self._values({"name": "record.partner_id.name"}), {"name": "Holder"}
        )

    ## Conversion of the results to the text Cyclos expects

    def test_results_are_converted_to_cyclos_text(self):
        values = self._values(
            {
                "empty": "partner_id.street",
                "yes": "True",
                "no": "False",
                "day": "partner_id.create_date.date()",
                "number": "2.5",
            }
        )
        self.assertEqual(values["empty"], "")
        self.assertEqual(values["yes"], "true")
        self.assertEqual(values["no"], "false")
        self.assertRegex(values["day"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(values["number"], "2.5")

    ## Refusals

    def test_record_result_is_refused(self):
        with self.assertRaisesRegex(UserError, "partner"):
            self._values({"partner": "partner_id"})

    def test_methods_of_records_are_refused(self):
        with self.assertRaisesRegex(UserError, "search"):
            self._values({"count": "partner_id.search([])"})

    def test_failing_expression_names_the_cyclos_field(self):
        with self.assertRaisesRegex(UserError, "broken"):
            self._values({"broken": "1 / 0"})

    def test_cyclos_field_mapped_once_for_all_groups(self):
        currency = self._currency({"city": "partner_id.city"})
        with self.assertRaisesRegex(ValidationError, "city"):
            currency.cyclos_user_mapping_id.write(
                {"line_ids": [(0, 0, {"name": "city", "value": "1"})]}
            )

    def test_cyclos_field_mapped_once_per_group(self):
        currency = self._currency()
        professional = currency._cyclos_group(PROFESSIONAL)
        self._add_line(currency, "city", '"Paris"', professional)
        with self.assertRaisesRegex(ValidationError, "Professionals"):
            self._add_line(
                currency, "city", '"Lyon"', professional | currency._cyclos_group(MEMBERS)
            )

    def test_line_naming_a_group_of_another_currency_is_refused(self):
        currency = self._currency()
        other = self._currency(ident="currencyB")
        with self.assertRaises(ValidationError):
            self._add_line(currency, "city", '"Paris"', other._cyclos_group(PROFESSIONAL))

    ## Lines per group

    def _add_line(self, currency, name, value, groups):
        currency.cyclos_user_mapping_id.write(
            {
                "line_ids": [
                    (0, 0, {"name": name, "value": value, "group_ids": [(6, 0, groups.ids)]})
                ]
            }
        )

    def test_line_naming_groups_applies_to_their_users_only(self):
        currency = self._currency({"city": "partner_id.city"})
        self._add_line(currency, "pro", '"yes"', currency._cyclos_group(PROFESSIONAL))
        member = self._wallet(currency, cyclos_id="1")
        professional = self._wallet(currency, cyclos_id="2")
        professional.cyclos_group_id = currency._cyclos_group(PROFESSIONAL)
        self.assertEqual(currency._cyclos_user_values(member), {"city": "Nantes"})
        self.assertEqual(
            currency._cyclos_user_values(professional), {"city": "Nantes", "pro": "yes"}
        )

    def test_line_naming_a_group_replaces_the_line_for_all_groups(self):
        currency = self._currency()
        self._add_line(currency, "name", '"Company"', currency._cyclos_group(PROFESSIONAL))
        self._add_line(currency, "name", "partner_id.name", currency.cyclos_group_ids.browse())
        member = self._wallet(currency, cyclos_id="1")
        professional = self._wallet(currency, cyclos_id="2")
        professional.cyclos_group_id = currency._cyclos_group(PROFESSIONAL)
        self.assertEqual(currency._cyclos_user_values(member), {"name": "Holder"})
        self.assertEqual(currency._cyclos_user_values(professional), {"name": "Company"})

    def test_wallet_of_an_unknown_group_gets_the_lines_for_all_groups(self):
        currency = self._currency({"city": "partner_id.city"})
        self._add_line(currency, "pro", '"yes"', currency._cyclos_group(PROFESSIONAL))
        wallet = self._wallet(currency)
        wallet.cyclos_group_id = False
        self.assertEqual(currency._cyclos_user_values(wallet), {"city": "Nantes"})

    def test_creation_uses_the_lines_of_the_group_of_the_rule(self):
        currency = self._currency({"city": "partner_id.city"})
        professional = currency._cyclos_group(PROFESSIONAL)
        currency.cyclos_group_rule_ids.cyclos_group_id = professional
        self._add_line(currency, "pro", '"yes"', professional)
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test", "city": "Nantes"}
        )
        cyclos = FakeCyclosUsers(editable=("city", "pro"))
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        self.assertEqual(payload["customValues"], {"city": "Nantes", "pro": "yes"})

    def test_sync_uses_the_lines_of_the_group_read_from_cyclos(self):
        currency = self._currency({"city": "partner_id.city"})
        self._add_line(currency, "pro", '"yes"', currency._cyclos_group(PROFESSIONAL))
        wallet = self._wallet(currency, cyclos_id="77")
        user = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}
        cyclos = FakeCyclosUsers(
            edit_data={"77": user}, editable=("city", "pro"), groups={"77": PROFESSIONAL}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            self._preview_wallet(wallet).preview_id.action_apply()
        (sent,) = cyclos.sent("put", "/users/77")
        self.assertEqual(sent["customValues"], {"city": "Nantes", "pro": "yes"})

    ## Fields read, as paths from the wallet

    def test_evaluation_records_paths_of_fields_read(self):
        currency = self._currency(
            {"city": "partner_id.city", "login": "cyclos_login", "n": "1"}
        )
        wallet = self._wallet(currency)
        _values, paths = currency._cyclos_user_values_and_paths(wallet)
        self.assertEqual(paths, {"partner_id.city", "cyclos_login"})

    ## Sending to Cyclos

    def test_creation_sends_the_mapped_fields_only(self):
        currency = self._currency(
            {"city": "partner_id.city", "name": '"Mapped name"'}
        )
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test", "city": "Nantes", "street": "1 rue X"}
        )
        cyclos = FakeCyclosUsers()
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        self.assertEqual(payload["customValues"], {"city": "Nantes"})
        self.assertEqual(payload["name"], "Mapped name")
        for unmapped in ("email", "username", "addresses"):
            self.assertNotIn(unmapped, payload)

    def test_sync_updates_mapped_fields_and_keeps_the_others(self):
        currency = self._currency({"city": "partner_id.city", "email": "partner_id.email"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(
            edit_data={
                "77": {
                    "name": "Cyclos name",
                    "username": "868256",
                    "email": "old@example.test",
                    "customValues": {"city": "Paris", "other": "kept"},
                    "version": 4,
                }
            }
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            self._preview_wallet(wallet).preview_id.action_apply()
        (sent,) = cyclos.sent("put", "/users/77")
        self.assertEqual(
            sent,
            {
                "name": "Cyclos name",
                "username": "868256",
                "email": "holder-77@example.test",
                "customValues": {"city": "Nantes", "other": "kept"},
                "version": 4,
            },
        )

    def test_sync_refuses_fields_cyclos_does_not_let_odoo_edit(self):
        currency = self._currency({"city": "partner_id.city", "secret": '"x"'})
        wallet = self._wallet(currency, cyclos_id="77")
        user = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}
        cyclos = FakeCyclosUsers(edit_data={"77": user})
        with patch(REQUEST_PATH, side_effect=cyclos):
            entry = self._preview_wallet(wallet)
        self.assertEqual(entry.state, "refused")
        self.assertIn("secret", entry.error)
        self.assertFalse(cyclos.sent("put", "/users/77"))

    def test_creation_refuses_fields_cyclos_does_not_let_odoo_set(self):
        currency = self._currency({"secret": '"x"'})
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test"}
        )
        cyclos = FakeCyclosUsers()
        with patch(REQUEST_PATH, side_effect=cyclos):
            with self.assertRaisesRegex(UserError, "secret"):
                partner._cyclos_add_user(currency)
        self.assertFalse(cyclos.sent("post", "/users"))

    def test_sync_all_continues_after_a_refused_wallet(self):
        currency = self._currency({"city": "partner_id.city"})
        refused = self._wallet(currency, cyclos_id="1")
        accepted = self._wallet(currency, cyclos_id="2")
        user = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}
        cyclos = FakeCyclosUsers(edit_data={"1": user, "2": user}, refuse={"1"})
        (refused | accepted).cyclos_user_values_sent = accepted.cyclos_user_values
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._bulk_preview(currency)
            accepted._cron_cyclos_sync_user_fields()
            plan.action_apply()
            accepted._cron_cyclos_sync_user_fields()
        self.assertEqual(len(cyclos.sent("put", "/users/2")), 1)
        self.assertIn("refused", refused.message_ids[0].body)
        self.assertTrue(accepted.exists())
