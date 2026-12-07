import json
from unittest.mock import Mock, patch

from odoo import Command
from odoo.exceptions import AccessError

from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

REQUESTS = "odoo.addons.lcc_cyclos_base.models.res_alt_currency.requests.request"
MANAGER = "lcc_lokavaluto_app_connection.group_wallet_accounts_manager"


class TestCyclosCreateResponseAccess(TransactionComponentCase):
    """The raw answer of Cyclos to a wallet creation is kept for the wallet
    accounts managers only: nothing else reads it."""

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Create response test currency",
                "ident": "create-response-test",
                "engine": "cyclos",
                "currency_unit_product_id": product.id,
                "cyclos_server_url": "http://cyclos.invalid/api",
            }
        )
        self.member = self._user("member", "base.group_portal")
        self.wallet = self.env["res.partner.backend"].create(
            {
                "name": "cyclos:777",
                "alt_currency_id": self.currency.id,
                "partner_id": self.member.partner_id.id,
                "ident": "777",
                "cyclos_id": "777",
                "cyclos_status": "pending",
                "cyclos_create_response": '{"user": {"id": "777"}}',
            }
        )

    def _user(self, login, *group_xmlids):
        return self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"create_response_{login}",
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ],
            }
        )

    def test_other_users_cannot_read_create_response(self):
        users = {
            "owner": self.member,
            "other member": self._user("other", "base.group_portal"),
            "internal": self._user("internal", "base.group_user"),
        }
        as_new_request(self.env)
        for label, user in users.items():
            with self.subTest(user=label):
                with self.assertRaises(AccessError):
                    self.wallet.with_user(user).read(["cyclos_create_response"])

    def test_wallet_manager_reads_create_response(self):
        manager = self._user("manager", "base.group_user", MANAGER)
        as_new_request(self.env)
        rows = self.wallet.with_user(manager).read(["cyclos_create_response"])
        self.assertEqual(rows[0]["cyclos_create_response"], '{"user": {"id": "777"}}')

    def test_wallet_manager_validation_stores_create_response(self):
        manager = self._user("manager", "base.group_user", MANAGER)
        answer = json.dumps({"status": "active"})
        as_new_request(self.env)
        with patch(REQUESTS, return_value=Mock(text=answer)):
            self.wallet.with_user(manager).cyclos_validate_user()
        self.assertEqual(self.wallet.cyclos_create_response, answer)

    def test_owner_still_gets_wallet_from_api(self):
        as_new_request(self.env)
        partner = self.member.partner_id.with_user(self.member)
        (currency,) = partner.get_partner_wallets_credentials()
        self.assertEqual(currency["accounts"][0]["owner_id"], "777")
