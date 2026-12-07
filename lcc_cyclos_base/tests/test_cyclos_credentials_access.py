from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError

from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

CREDENTIAL_FIELDS = [
    "cyclos_server_login",
    "cyclos_server_password",
    "cyclos_client_token",
]


class TestCyclosCredentialsAccess(TransactionComponentCase):
    """The Cyclos administrator credentials of a currency are readable by
    Settings administrators only, yet used for every Cyclos call."""

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Credentials test currency",
                "ident": "credentials-test",
                "engine": "cyclos",
                "currency_unit_product_id": product.id,
                "cyclos_server_url": "http://cyclos.invalid/api",
                "cyclos_server_login": "cyclos-admin",
                "cyclos_server_password": "cyclos-secret",
                "cyclos_client_token": "cyclos-token",
            }
        )

    def _user(self, login, *group_xmlids):
        return self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"cyclos_credentials_{login}",
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ],
            }
        )

    def _restricted_users(self):
        return {
            "public": self.env.ref("base.public_user"),
            "portal": self._user("portal", "base.group_portal"),
            "internal": self._user("internal", "base.group_user"),
            "full_manager": self._user(
                "full",
                "base.group_user",
                "lcc_lokavaluto_app_connection.group_wallet_full_manager",
            ),
        }

    def test_restricted_users_cannot_read_credentials(self):
        restricted_users = self._restricted_users()
        as_new_request(self.env)
        for label, user in restricted_users.items():
            currency = self.currency.with_user(user)
            for field in CREDENTIAL_FIELDS:
                with self.subTest(user=label, field=field):
                    with self.assertRaises(AccessError):
                        currency.read([field])
            with self.subTest(user=label, read="all fields"):
                row = currency.read()[0]
                self.assertFalse(set(CREDENTIAL_FIELDS) & set(row))

    def test_settings_admin_reads_credentials(self):
        admin = self._user("admin", "base.group_user", "base.group_system")
        row = self.currency.with_user(admin).read(CREDENTIAL_FIELDS)[0]
        self.assertEqual(row["cyclos_server_login"], "cyclos-admin")
        self.assertEqual(row["cyclos_server_password"], "cyclos-secret")

    def test_cyclos_call_of_a_portal_user_authenticates(self):
        """Portal flows (login, top-up) still call Cyclos as administrator."""
        portal = self._user("caller", "base.group_portal")
        as_new_request(self.env)
        with patch(
            "odoo.addons.lcc_cyclos_base.models.res_alt_currency.requests.request"
        ) as request:
            request.return_value.json.return_value = {}
            self.currency.with_user(portal)._cyclos_rest_call("GET", "/users")
        auth = request.call_args.kwargs["auth"]
        self.assertEqual(
            (auth.username, auth.password), ("cyclos-admin", "cyclos-secret")
        )

    def test_credentials_are_not_tracked(self):
        """A credential change leaves no copy in the chatter history."""
        ## Changes in the creating transaction are never tracked: end it.
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.currency.write(
            {
                "cyclos_server_login": "new-admin",
                "cyclos_server_password": "new-secret",
                "cyclos_client_token": "new-token",
            }
        )
        self.env.flush_all()
        self.env.cr.precommit.run()
        tracked = self.env["mail.tracking.value"].search(
            [
                ("mail_message_id.model", "=", "res.alt.currency"),
                ("mail_message_id.res_id", "=", self.currency.id),
                ("field.name", "in", CREDENTIAL_FIELDS),
            ]
        )
        self.assertFalse(tracked)
