from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError

import odoo.addons.lcc_lokavaluto_app_connection.services as svc
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

from .common import ComchainTestCase

SECRET_FIELDS = ["comchain_wallet", "comchain_message_key"]


class TestWalletKeystoreAccess(ComchainTestCase):
    """A member's encrypted keystore and message key go to that member
    only, plus Settings administrators and wallet full managers."""

    def _member(self, login, addr, **kw):
        member = self._make_user_and_wallet(
            login,
            addr=addr,
            comchain_wallet=f'"{login} keystore"',
            comchain_message_key=f"{login} message key",
            **kw,
        )
        member.user.write(
            {"groups_id": [Command.set([self.env.ref("base.group_portal").id])]}
        )
        return member

    def _user(self, login, *group_xmlids):
        return self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"keystore_test_{login}",
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ],
            }
        )

    def _backend_credentials(self, user):
        as_new_request(self.env)
        collection = self.env["lokavaluto.private.services"].with_user(user).browse(1)
        with collection.work_on("res.partner.backend") as work:
            return work.component(usage="partner").backend_credentials()

    def _wallet_get(self, caller, wallet_ident):
        as_new_request(self.env)
        service = self._get_wallet_service(caller.user)
        with patch.object(svc, "request", self._mock_request(caller, "wallet/0")):
            return service.get(wallet_ident)

    def test_other_users_cannot_read_keystore(self):
        alice = self._member("alice", "0xa11ce")
        users = {
            "other member": self._member("bob", "0xb0b").user,
            "portal": self._user("portal", "base.group_portal"),
            "internal": self._user("internal", "base.group_user"),
            "accounts manager": self._user(
                "accounts",
                "base.group_user",
                "lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
            ),
        }
        as_new_request(self.env)
        for label, user in users.items():
            wallet = alice.wallet.with_user(user)
            for field in SECRET_FIELDS:
                with self.subTest(user=label, field=field):
                    with self.assertRaises(AccessError):
                        wallet.read([field])
            with self.subTest(user=label, call="get_wallet_json_data"):
                accounts = wallet.get_wallet_json_data()["accounts"]
                keys = {key for account in accounts for key in account}
                self.assertFalse({"wallet", "message_key"} & keys)

    def test_owner_gets_own_keystore_from_api(self):
        alice = self._member("alice", "0xa11ce")
        (currency,) = self._backend_credentials(alice.user)
        (account,) = currency["accounts"]
        self.assertEqual(account["wallet"], "alice keystore")
        self.assertEqual(account["message_key"], "alice message key")

    def test_wallet_admin_gets_account_without_keystore(self):
        """A comchain admin manages other wallets without their keys."""
        admin = self._member("walletadmin", "0xad", comchain_type="2")
        self._member("alice", "0xa11ce")
        account = self._wallet_get(admin, "0xa11ce")
        self.assertEqual(account["comchain"]["accountType"], 0)
        self.assertNotIn("wallet", account)
        self.assertNotIn("message_key", account)

    def test_privileged_users_read_keystore(self):
        alice = self._member("alice", "0xa11ce")
        privileged = {
            "full manager": self._user(
                "full",
                "base.group_user",
                "lcc_lokavaluto_app_connection.group_wallet_full_manager",
            ),
            "admin": self._user("admin", "base.group_user", "base.group_system"),
        }
        for label, user in privileged.items():
            with self.subTest(user=label):
                row = alice.wallet.with_user(user).read(SECRET_FIELDS)[0]
                self.assertEqual(row["comchain_wallet"], '"alice keystore"')

    def test_balance_of_a_member_wallet_needs_no_keystore_access(self):
        """Credit requests read the balance whoever triggers them."""
        alice = self._member("alice", "0xa11ce")
        bob = self._member("bob", "0xb0b")
        as_new_request(self.env)
        with patch("odoo.addons.lcc_comchain_base.models.wallet.pyc3l") as pyc3l:
            from_json = pyc3l.Wallet.from_json
            from_json.return_value.nantBalance = 42
            result = alice.wallet.with_user(bob.user)._get_wallet_balance()
        self.assertEqual(result, {"success": True, "response": 42})
        from_json.assert_called_once_with('"alice keystore"')

    def test_keystore_is_not_tracked(self):
        """A keystore change leaves no copy in the chatter history."""
        alice = self._member("alice", "0xa11ce")
        ## Changes in the creating transaction are never tracked: end it.
        self.env.flush_all()
        self.env.cr.precommit.run()
        alice.wallet.write(
            {"comchain_wallet": '"new keystore"', "comchain_message_key": "new key"}
        )
        self.env.flush_all()
        self.env.cr.precommit.run()
        tracked = self.env["mail.tracking.value"].search(
            [
                ("mail_message_id.model", "=", "res.partner.backend"),
                ("mail_message_id.res_id", "=", alice.wallet.id),
                ("field.name", "in", SECRET_FIELDS),
            ]
        )
        self.assertFalse(tracked)
