from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests.common import new_test_user

from .test_cyclos_user_fields import (
    REQUEST_PATH,
    CyclosUserFieldsCase,
    FakeCyclosUsers,
)

## Groups as ``GET /users/groups-for-registration`` returns them: Cyclos
## groups may have no internal name.
REGISTRATION_GROUPS = [
    {"id": "100", "internalName": "members", "name": "Members"},
    {"id": "200", "internalName": "professional", "name": "Professionals"},
    {"id": "300", "internalName": None, "name": "Former members"},
]
PROFESSIONAL = REGISTRATION_GROUPS[1]
## Cyclos user as ``GET /users/{id}/data-for-edit`` returns it.
CYCLOS_USER = {"name": "n", "username": "u", "email": "e", "customValues": {}, "version": 1}


class TestCyclosGroups(CyclosUserFieldsCase):
    """Groups of the Cyclos users of a currency, as Odoo knows them."""

    def _load(self, currency, groups=REGISTRATION_GROUPS):
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers(registration_groups=groups)):
            currency.cyclos_load_groups()

    def _groups(self, currency):
        return {
            (group.cyclos_id, group.internal_name or None, group.name)
            for group in currency.cyclos_group_ids
        }

    ## Loading the groups from Cyclos

    def test_groups_are_loaded_from_cyclos(self):
        currency = self._currency()
        self._load(currency)
        self.assertEqual(
            self._groups(currency),
            {
                ("100", "members", "Members"),
                ("200", "professional", "Professionals"),
                ("300", None, "Former members"),
            },
        )

    def test_loading_again_updates_labels_without_duplicating(self):
        currency = self._currency()
        self._load(currency)
        self._load(currency, [{"id": "100", "internalName": "members", "name": "Adherents"}])
        self.assertIn(("100", "members", "Adherents"), self._groups(currency))
        self.assertEqual(len(currency.cyclos_group_ids), 3)

    def test_group_named_before_loading_gets_its_id(self):
        currency = self._currency()
        named = currency._cyclos_group_for_reference("members")
        self.assertFalse(named.cyclos_id)
        self._load(currency)
        self.assertEqual(named.cyclos_id, "100")
        self.assertEqual(len(currency.cyclos_group_ids), 3)

    def test_cyclos_designates_a_group_by_internal_name_or_else_by_id(self):
        currency = self._currency()
        self._load(currency)
        by_id = {group.cyclos_id: group for group in currency.cyclos_group_ids}
        self.assertEqual(by_id["100"].reference(), "members")
        self.assertEqual(by_id["300"].reference(), "300")
        self.assertEqual(by_id["300"].display_name, "Former members (300)")
        self.assertEqual(currency._cyclos_group_for_reference("300"), by_id["300"])

    ## Group of the user of a wallet

    def test_creation_records_the_group_of_the_new_user(self):
        currency = self._currency({"name": "partner_id.name"})
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test"}
        )
        cyclos = FakeCyclosUsers()
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        self.assertEqual(payload["group"], "members")
        self.assertEqual(partner.lcc_backend_ids.cyclos_group_id.reference(), "members")

    def test_group_without_internal_name_is_sent_by_id(self):
        currency = self._currency({"name": "partner_id.name"})
        currency.cyclos_group_rule_ids.cyclos_group_id = (
            currency._cyclos_group_for_reference("300")
        )
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test"}
        )
        cyclos = FakeCyclosUsers()
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        self.assertEqual(payload["group"], "300")

    def test_close_preview_does_not_change_wallet_or_register_remote_group(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        original = wallet.cyclos_group_id
        groups = currency.cyclos_group_ids
        fake = FakeCyclosUsers(edit_data={"77": CYCLOS_USER}, groups={"77": PROFESSIONAL})
        with patch(REQUEST_PATH, side_effect=fake):
            row = self._preview_wallet(wallet)
            self.assertEqual(row.state, "ready", row.error)
            self.assertEqual(row.group_name, "Professionals")
            row.preview_id.action_close()
        self.env.invalidate_all()
        self.assertEqual(wallet.cyclos_group_id, original)
        self.assertEqual(currency.cyclos_group_ids, groups)

    def test_sync_reads_the_group_from_cyclos_first(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER}, groups={"77": PROFESSIONAL}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            self._preview_wallet(wallet).preview_id.action_apply()
        self.assertEqual(wallet.cyclos_group_id.cyclos_id, "200")
        self.assertEqual(wallet.cyclos_group_id.alt_currency_id, currency)
        self.assertEqual(wallet.cyclos_group_id.name, "Professionals")
        urls = [url for _method, url, _kwargs in cyclos.calls]
        self.assertTrue(urls[0].endswith("/77/group"), urls)
        self.assertEqual(len(cyclos.sent("put", "/users/77")), 1)

    def test_group_read_is_kept_when_cyclos_refuses_the_values(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(
            edit_data={"77": CYCLOS_USER}, groups={"77": PROFESSIONAL}, refuse={"77"}
        )
        with patch(REQUEST_PATH, side_effect=cyclos):
            self._preview_wallet(wallet).preview_id.action_apply()
        self.assertIn("refused", wallet.cyclos_user_sync_error)
        self.assertEqual(wallet.cyclos_group_id.internal_name, "professional")

    def test_nothing_is_sent_when_the_group_cannot_be_read(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency, cyclos_id="77")
        cyclos = FakeCyclosUsers(unreachable=True)
        with patch(REQUEST_PATH, side_effect=cyclos):
            row = self._preview_wallet(wallet)
        self.assertIn("unreachable", row.error)
        self.assertFalse(wallet.cyclos_user_sync_error or row.log_id)
        self.assertFalse(wallet.cyclos_user_values_refused)
        self.assertEqual(len(cyclos.calls), 1)

    ## Protection of the groups

    def test_group_named_by_a_line_cannot_be_deleted(self):
        currency = self._currency()
        group = currency._cyclos_group(REGISTRATION_GROUPS[1])
        currency.cyclos_user_mapping_id.write(
            {
                "line_ids": [
                    (0, 0, {"name": "pro", "value": '"yes"', "group_ids": [(6, 0, group.ids)]})
                ]
            }
        )
        with self.assertRaises(ValidationError):
            group.unlink()

    def test_groups_are_loaded_only_by_those_who_may_change_the_currency(self):
        currency = self._currency()
        reader = new_test_user(self.env, login="currency-reader", groups="base.group_user")
        with self.assertRaises(AccessError):
            currency.with_user(reader).cyclos_load_groups()
