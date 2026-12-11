import importlib.util
import os
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.modules.module import get_module_path
from odoo.tests.common import Form

from odoo.addons.lcc_cyclos_base.models.cyclos_user_field import (
    DEFAULT_CYCLOS_USER_FIELDS,
)

from .common import ADDRESS_CONFIGURATION, REQUEST_PATH, FakeCyclosUsers, add_group_rule
from .test_cyclos_user_fields import CyclosUserFieldsCase

## Cyclos user as ``GET /users/{id}/data-for-edit`` returns it.
CYCLOS_USER = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}
## Address configuration of a Cyclos requiring an address, as Moneko's.
REQUIRED_ADDRESS = {**ADDRESS_CONFIGURATION, "availability": "required"}
DEFAULT_NAMES = [name for name, _value in DEFAULT_CYCLOS_USER_FIELDS]


class TestCyclosUserFieldsDefaults(CyclosUserFieldsCase):
    """The lines are the only source of the fields of Cyclos users: default
    lines, and fields Cyclos requires."""

    def _default_currency(self):
        unit_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        return self.env["res.alt.currency"].create(
            {
                "name": "Default currency",
                "ident": "currencyD",
                "engine": "cyclos",
                "currency_unit_product_id": unit_product.id,
                "cyclos_server_url": "https://cyclos.example.test/api",
                "cyclos_web_url": "https://cyclos.example.test",
            }
        )

    def _holder(self, **values):
        return self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test", **values}
        )

    def _create(self, currency, partner, cyclos):
        if not currency.cyclos_group_rule_ids:
            add_group_rule(currency)
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        return payload

    ## Default lines

    def test_new_cyclos_currency_gets_the_default_lines(self):
        currency = self._default_currency()
        self.assertEqual(currency.cyclos_user_mapping_id.line_ids.mapped("name"), DEFAULT_NAMES)
        self.assertFalse(currency.cyclos_user_mapping_id.line_ids.group_ids)

    def test_choosing_the_cyclos_engine_in_the_form_elects_a_default_mapping_on_save(self):
        form = Form(self.env["res.alt.currency"])
        form.name = "Cyclos form currency"
        form.ident = "form-currency"
        form.engine = "cyclos"
        currency = form.save()
        self.assertEqual(currency.cyclos_user_mapping_id.line_ids.mapped("name"), DEFAULT_NAMES)

    def test_default_lines_send_what_odoo_sent_before(self):
        partner = self._holder(
            street="1 rue Crébillon",
            street2="Bât. B",
            zip="44000",
            city="Nantes",
            partner_latitude=47.2,
            partner_longitude=-1.5,
        )
        payload = self._create(self._default_currency(), partner, FakeCyclosUsers())
        self.assertEqual(payload["name"], "New holder")
        self.assertEqual(payload["email"], "new@example.test")
        self.assertNotIn("username", payload)
        (address,) = payload["addresses"]
        self.assertEqual(
            {k: v for k, v in address.items() if k != "location"},
            {
                "name": "New holder",
                "addressLine1": "1 rue Crébillon",
                "addressLine2": "Bât. B",
                "zip": "44000",
                "city": "Nantes",
                "defaultAddress": True,
                "hidden": True,
            },
        )
        self.assertAlmostEqual(address["location"]["latitude"], 47.2)
        self.assertAlmostEqual(address["location"]["longitude"], -1.5)

    def test_default_lines_send_no_position_for_a_contact_without_one(self):
        partner = self._holder(street="1 rue Crébillon", zip="44000", city="Nantes")
        payload = self._create(self._default_currency(), partner, FakeCyclosUsers())
        self.assertIsNone(payload["addresses"][0]["location"])

    def test_default_lines_send_no_address_for_a_contact_without_one(self):
        payload = self._create(self._default_currency(), self._holder(), FakeCyclosUsers())
        self.assertNotIn("addresses", payload)

    ## Fields Cyclos requires

    def _refused_creation(self, mapping, cyclos, **partner_values):
        currency = self._currency(mapping)
        with self.assertRaises(UserError) as raised:
            self._create(currency, self._holder(**partner_values), cyclos)
        self.assertFalse(cyclos.sent("post", "/users"))
        return str(raised.exception)

    def test_creation_refused_without_a_required_email(self):
        message = self._refused_creation(
            {"name": "partner_id.name"}, FakeCyclosUsers(requirements={"emailRequired": True})
        )
        self.assertIn("email", message)
        self.assertIn("New holder", message)

    def test_creation_refused_without_a_login_cyclos_does_not_generate(self):
        message = self._refused_creation(
            {"name": "partner_id.name"},
            FakeCyclosUsers(requirements={"generatedUsername": False}),
        )
        self.assertIn("username", message)

    def test_creation_refused_without_a_required_custom_field(self):
        cyclos = FakeCyclosUsers(
            requirements={"customFields": [{"internalName": "lastname", "required": True}]}
        )
        self.assertIn("lastname", self._refused_creation({"name": "partner_id.name"}, cyclos))

    def test_creation_refused_without_the_address_cyclos_requires(self):
        message = self._refused_creation(
            dict(DEFAULT_CYCLOS_USER_FIELDS),
            FakeCyclosUsers(address_configuration=REQUIRED_ADDRESS),
        )
        for field in ("address.addressLine1", "address.city", "address.zip"):
            self.assertIn(field, message)

    def test_creation_refused_with_an_incomplete_address(self):
        message = self._refused_creation(
            {"name": "partner_id.name", "address.city": "partner_id.city"},
            FakeCyclosUsers(),
            city="Nantes",
        )
        for field in ("address.addressLine1", "address.name", "address.zip"):
            self.assertIn(field, message)

    def test_creation_with_the_required_fields(self):
        currency = self._currency(dict(DEFAULT_CYCLOS_USER_FIELDS))
        partner = self._holder(street="1 rue Crébillon", zip="44000", city="Nantes")
        cyclos = FakeCyclosUsers(
            requirements={"emailRequired": True}, address_configuration=REQUIRED_ADDRESS
        )
        self.assertEqual(self._create(currency, partner, cyclos)["email"], "new@example.test")

    def test_sync_refuses_to_empty_a_required_field(self):
        currency = self._currency({"email": "partner_id.email"})
        wallet = self._wallet(currency, cyclos_id="77", email=False)
        cyclos = FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER}, requirements={"emailRequired": True}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            plan = self._definition(currency, never_empty=False)
            entry = self._open_preview(plan).entry_ids
        self.assertEqual(entry.state, "refused")
        self.assertIn("email", entry.error)
        self.assertFalse(cyclos.sent("put", "/users/77"))

    def test_sync_keeps_required_fields_not_mapped(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER}, requirements={"emailRequired": True}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            self._preview_wallet(wallet).preview_id.action_apply()
        self.assertEqual(cyclos.sent("put", "/users/77")[0]["email"], "e")

    def test_sync_refuses_to_create_an_incomplete_address(self):
        currency = self._currency({"address.city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        with patch(REQUEST_PATH, side_effect=cyclos):
            entry = self._preview_wallet(wallet)
        self.assertEqual(entry.state, "refused")
        self.assertRegex(entry.error, r"address\.addressLine1, address\.zip")
        self.assertFalse(cyclos.sent("post", "/77/addresses"))

    ## Module update

    def _migrate(self):
        path = get_module_path("lcc_cyclos_base")
        spec = importlib.util.spec_from_file_location(
            "lcc_cyclos_base_post_migrate_16_0_1_14_0",
            os.path.join(path, "migrations", "16.0.1.14.0", "post-migrate.py"),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, "16.0.1.7.0")

    def test_update_adds_the_default_lines_not_mapped_yet(self):
        currency = self._currency({"name": "cyclos_login", "city": "partner_id.city"})
        self._definition(currency, automatic=True)
        wallet = self._wallet(currency)
        wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        self.env.flush_all()
        self._migrate()
        self.env.invalidate_all()
        lines = {line.name: line.value for line in currency.cyclos_user_mapping_id.line_ids}
        self.assertEqual(set(lines), {"city", *DEFAULT_NAMES})
        self.assertEqual(lines["name"], "cyclos_login")
        self.assertEqual(lines["email"], "partner_id.email")
        ## The migration leaves wallet columns alone; the next computation sees the additions.
        wallet.modified(["alt_currency_id"])
        self.assertTrue(wallet.cyclos_user_sync_needed)
