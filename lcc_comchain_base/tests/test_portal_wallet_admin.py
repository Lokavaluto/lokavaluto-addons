from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessDenied

import odoo.addons.lcc_lokavaluto_app_connection.services as svc
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

from .common import ComchainTestCase


class TestPortalWalletAdmin(ComchainTestCase):
    """A member holding a comchain admin wallet administers the wallets of
    the others through the API with a mere portal account: what the API
    answers does not depend on the Odoo rights of who asks."""

    def setUp(self):
        super().setUp()
        self.env["topup.rule"].search([]).write({"active": False})
        safe, odoo = self._make_users("safe", "odoo")
        self.comchain_currency.write(
            {
                "safe_wallet_partner_id": safe.partner_id.id,
                "odoo_wallet_partner_id": odoo.partner_id.id,
            }
        )
        self._make_comchain_wallet(safe, addr="5afe", comchain_id="5afe")
        self._make_comchain_wallet(odoo, addr="0d00", comchain_id="0d00")
        self.env["reconversion.rule"].create(
            {
                "name": "Everyone reconverts",
                "sequence": 1,
                "wallet_domain": "[]",
                "is_reconversion_allowed": True,
            }
        )
        self.admin = self._member("walletadmin", "0xad", comchain_type="2")
        self.bob = self._member(
            "bob", "0xb0b", comchain_wallet='"bob keystore"', comchain_message_key="k"
        )
        self.bob.user.partner_id.street = "1 rue Privee"

    ## Helpers

    def _member(self, login, addr, **kw):
        member = self._make_user_and_wallet(login, addr=addr, **kw)
        member.user.write(
            {"groups_id": [Command.set([self.env.ref("base.group_portal").id])]}
        )
        return member

    def _wallet_api(self, caller, endpoint, wallet_ident):
        service = self._get_wallet_service(caller.user)
        as_new_request(self.env)
        with patch.object(svc, "request", self._mock_request(caller, "wallet/0")):
            return getattr(service, endpoint)(wallet_ident)

    ## What a portal wallet admin gets about another member

    def test_portal_admin_gets_wallet_of_other_member(self):
        self.env["topup.rule"].create(
            {
                "name": "No top-up for Bob",
                "sequence": 1,
                "wallet_domain": "[('partner_id.name', '=', 'Bob')]",
                "is_topup_allowed": False,
            }
        )
        account = self._wallet_api(self.admin, "get", "0xb0b")
        self.assertEqual(account["comchain"]["accountType"], 0)
        ## The rule is on Bob's partner, which the admin cannot read.
        self.assertIs(account["is_topup_allowed"], False)
        self.assertNotIn("wallet", account)

    def test_portal_admin_gets_contact_info_of_other_member(self):
        info = self._wallet_api(self.admin, "contact_info", "0xb0b")
        self.assertEqual(
            (info["user"]["name"], info["user"]["street"]), ("Bob", "1 rue Privee")
        )

    def test_portal_admin_gets_permissions_of_other_member(self):
        self.assertEqual(
            self._wallet_api(self.admin, "authorized_actions", "0xb0b"), ["reconvert"]
        )
        self.assertEqual(self._wallet_api(self.admin, "auth_context", "0xb0b"), [])

    def test_member_without_admin_wallet_is_refused(self):
        mallory = self._member("mallory", "0x666")
        for endpoint in ("get", "contact_info", "authorized_actions", "auth_context"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(AccessDenied):
                    self._wallet_api(mallory, endpoint, "0xb0b")

    ## What a member gets about the currency's safe wallet

    def test_member_allowed_to_reconvert_gets_safe_wallet(self):
        """Its public name and address, where reconversions are sent."""
        as_new_request(self.env)
        data = self.bob.wallet.with_user(self.bob.user).get_wallet_json_data()
        recipient = data["safe_wallet_recipient"]
        self.assertEqual(recipient["name"], "Safe")
        self.assertEqual(recipient["monujo_backends"], {"comchain:testcomchain": ["5afe"]})
