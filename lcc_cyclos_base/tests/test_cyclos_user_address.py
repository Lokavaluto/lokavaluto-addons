from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError

from .test_cyclos_user_fields import REQUEST_PATH, CyclosUserFieldsCase, FakeCyclosUsers

## Cyclos user as ``GET /users/{id}/data-for-edit`` returns it.
CYCLOS_USER = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}
## Default address of the Cyclos user 77, as ``GET /{user}/addresses/list-data``
## lists it and ``GET /addresses/{id}/data-for-edit`` returns it.
LISTED_ADDRESS = {"id": "5", "name": "Home", "defaultAddress": True, "hidden": False}
EDITED_ADDRESS = {
    "name": "Home",
    "addressLine1": "1 rue Kept",
    "zip": "75000",
    "city": "Paris",
    "location": {"latitude": 0.0, "longitude": 0.0},
    "defaultAddress": True,
    "hidden": False,
    "version": 3,
}


class TestCyclosUserAddress(CyclosUserFieldsCase):
    """Fields of the default address of Cyclos users, given by lines named
    ``address.<field>``."""

    def _cyclos(self, addresses=None, **kwargs):
        return FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER},
            addresses={"77": [LISTED_ADDRESS]} if addresses is None else addresses,
            address_edit={"5": EDITED_ADDRESS},
            **kwargs,
        )

    def _sync(self, mapping, cyclos, **partner_values):
        currency = self._currency(mapping)
        wallet = self._wallet(currency, cyclos_id="77", **partner_values)
        with patch(REQUEST_PATH, side_effect=cyclos):
            wallet.cyclos_sync_user_fields()
        return wallet

    ## Lines

    def test_fields_odoo_cannot_set_are_refused(self):
        for name in ("phone", "image", "accountNumber", "address", "address.planet"):
            with self.subTest(name=name), self.assertRaisesRegex(ValidationError, "address.city"):
                with self.env.cr.savepoint():
                    self._currency({name: '"x"'})

    def test_address_fields_are_accepted(self):
        currency = self._currency(
            {
                "address.city": "partner_id.city",
                "address.name": "partner_id.name",
                "address.location.latitude": "partner_id.partner_latitude",
            }
        )
        self.assertEqual(len(currency.cyclos_user_mapping_id.line_ids), 3)

    ## Synchronization

    def test_sync_updates_the_default_address_keeping_the_fields_not_mapped(self):
        cyclos = self._cyclos()
        self._sync({"address.city": "partner_id.city", "address.zip": "partner_id.zip"}, cyclos, zip="44000")
        (sent,) = cyclos.sent("put", "/addresses/5")
        self.assertEqual(sent, {**EDITED_ADDRESS, "city": "Nantes", "zip": "44000"})

    def test_sync_of_address_fields_only_leaves_the_user_alone(self):
        cyclos = self._cyclos()
        self._sync({"address.city": "partner_id.city"}, cyclos)
        self.assertFalse(cyclos.sent("put", "/users/77"))
        self.assertEqual(len(cyclos.sent("put", "/addresses/5")), 1)

    def test_sync_sends_user_and_address_fields(self):
        cyclos = self._cyclos()
        wallet = self._sync({"name": "partner_id.name", "address.city": "partner_id.city"}, cyclos)
        (user,) = cyclos.sent("put", "/users/77")
        self.assertEqual(user["name"], "Holder")
        self.assertNotIn("address.city", user["customValues"])
        self.assertEqual(cyclos.sent("put", "/addresses/5")[0]["city"], "Nantes")
        self.assertEqual(wallet.cyclos_user_values_sent, wallet.cyclos_user_values)

    def test_user_without_address_gets_a_hidden_default_one(self):
        cyclos = self._cyclos(addresses={})
        self._sync(
            {
                "address.addressLine1": "partner_id.street",
                "address.zip": "partner_id.zip",
                "address.city": "partner_id.city",
            },
            cyclos,
            street="1 rue X",
            zip="44000",
        )
        (sent,) = cyclos.sent("post", "/77/addresses")
        self.assertEqual(
            sent,
            {
                "name": "Address 1",
                "addressLine1": "1 rue X",
                "zip": "44000",
                "city": "Nantes",
                "defaultAddress": True,
                "hidden": True,
            },
        )

    def test_label_alone_creates_no_address(self):
        cyclos = self._cyclos(addresses={})
        self._sync({"address.name": "partner_id.name"}, cyclos)
        self.assertFalse(cyclos.sent("post", "/77/addresses"))

    def test_no_address_is_created_from_empty_fields(self):
        cyclos = self._cyclos(addresses={})
        self._sync({"address.city": "partner_id.city"}, cyclos, city=False)
        self.assertFalse(cyclos.sent("post", "/77/addresses"))

    def test_address_field_not_used_by_cyclos_is_refused_before_sending(self):
        cyclos = self._cyclos()
        with self.assertRaisesRegex(UserError, "address.country"):
            self._sync({"name": '"x"', "address.country": '"FR"'}, cyclos)
        self.assertFalse(cyclos.sent("put", "/users/77"))
        self.assertFalse(cyclos.sent("put", "/addresses/5"))

    def test_address_odoo_may_not_edit_is_refused(self):
        cyclos = self._cyclos(editable=("name",))
        with self.assertRaisesRegex(UserError, "address.city"):
            self._sync({"address.city": "partner_id.city"}, cyclos)
        self.assertFalse(cyclos.sent("put", "/addresses/5"))

    def test_several_default_addresses_are_refused(self):
        cyclos = self._cyclos(addresses={"77": [LISTED_ADDRESS, {**LISTED_ADDRESS, "id": "6"}]})
        with self.assertRaisesRegex(UserError, "Holder"):
            self._sync({"address.city": "partner_id.city"}, cyclos)

    def test_address_refused_after_the_user_is_sent_again_later(self):
        currency = self._currency({"name": "partner_id.name", "address.city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = self._cyclos(refuse={"5"})
        with patch(REQUEST_PATH, side_effect=cyclos):
            wallet._cyclos_sync_user_fields_recording_errors()
        self.assertEqual(len(cyclos.sent("put", "/users/77")), 1)
        self.assertIn("address refused", wallet.cyclos_user_sync_error)
        self.assertFalse(wallet.cyclos_user_values_sent)

    ## Position

    def _sent_location(self, latitude, longitude):
        cyclos = self._cyclos()
        self._sync(
            {
                "address.location.latitude": latitude,
                "address.location.longitude": longitude,
            },
            cyclos,
            partner_latitude=47.2184,
            partner_longitude=-1.5536,
        )
        (sent,) = cyclos.sent("put", "/addresses/5")
        return sent["location"]

    def test_position_is_sent_when_both_coordinates_are_given(self):
        location = self._sent_location(
            "partner_id.partner_latitude", "partner_id.partner_longitude"
        )
        self.assertEqual(set(location), {"latitude", "longitude"})
        self.assertAlmostEqual(location["latitude"], 47.2184, places=6)
        self.assertAlmostEqual(location["longitude"], -1.5536, places=6)

    def test_position_is_removed_when_both_coordinates_are_empty(self):
        self.assertIsNone(self._sent_location('""', '""'))

    def test_position_with_one_coordinate_is_refused(self):
        with self.assertRaisesRegex(UserError, "address.location.longitude"):
            self._sent_location("partner_id.partner_latitude", '""')

    def test_position_with_one_coordinate_mapped_is_refused(self):
        cyclos = self._cyclos()
        with self.assertRaisesRegex(UserError, "address.location.longitude"):
            self._sync({"address.location.latitude": '""'}, cyclos)
        self.assertFalse(cyclos.sent("put", "/addresses/5"))

    def test_position_that_is_not_a_number_is_refused(self):
        with self.assertRaisesRegex(UserError, "Holder"):
            self._sent_location('"north"', '"west"')

    def test_position_not_mapped_is_kept(self):
        cyclos = self._cyclos()
        self._sync({"address.city": "partner_id.city"}, cyclos)
        (sent,) = cyclos.sent("put", "/addresses/5")
        self.assertEqual(sent["location"], EDITED_ADDRESS["location"])

    ## Creation

    def _create(self, mapping, cyclos, **partner_values):
        currency = self._currency(mapping)
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test", "city": "Nantes", **partner_values}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        return payload

    def test_creation_sends_the_address_of_the_lines(self):
        payload = self._create(
            {
                "name": "partner_id.name",
                "address.name": '"Home"',
                "address.addressLine1": "partner_id.street",
                "address.city": "partner_id.city",
                "address.zip": "partner_id.zip",
            },
            FakeCyclosUsers(),
            street="1 rue X",
            zip="44000",
        )
        self.assertEqual(
            payload["addresses"],
            [
                {
                    "name": "Home",
                    "addressLine1": "1 rue X",
                    "city": "Nantes",
                    "zip": "44000",
                    "defaultAddress": True,
                    "hidden": True,
                }
            ],
        )
        self.assertNotIn("address.city", payload["customValues"])

    def test_creation_refuses_address_fields_not_used_by_cyclos(self):
        cyclos = FakeCyclosUsers()
        with self.assertRaisesRegex(UserError, "address.country"):
            self._create({"address.country": '"FR"'}, cyclos)
        self.assertFalse(cyclos.sent("post", "/users"))
