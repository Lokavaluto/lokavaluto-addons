from unittest.mock import MagicMock, patch

from odoo import Command
from odoo.exceptions import AccessDenied, MissingError

import odoo.addons.lcc_lokavaluto_app_connection.services as svc
from odoo.addons.component.tests.common import TransactionComponentCase


class TestCyclosWalletArchive(TransactionComponentCase):
    """A Cyclos member cannot archive another member's wallet through
    ``POST /wallet/<ident>/archive``.

    The endpoint has no action gate, and the Cyclos ``_archive_wallet``
    checks no permission before writing as superuser: the attack is
    stopped by another boundary, which depends on the installed modules.
    """

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Archive test currency",
                "ident": "archive-test",
                "engine": "cyclos",
                "currency_unit_product_id": product.id,
            }
        )

    def _member(self, login, cyclos_id):
        user = self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"cyclos_archive_{login}",
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            }
        )
        wallet = self.env["res.partner.backend"].create(
            {
                "name": f"cyclos:{cyclos_id}",
                "alt_currency_id": self.currency.id,
                "partner_id": user.partner_id.id,
                "ident": cyclos_id,
                "cyclos_id": cyclos_id,
                "cyclos_status": "active",
            }
        )
        return user, wallet

    def _archive_as(self, user, caller_ident, target_ident):
        """Call the endpoint as Monujo does for *user*."""
        http_request = MagicMock(_common_features=None)
        http_request.httprequest.headers = {
            "X-Lokapi-Caller-User-Uri": (
                f"cyclos://{self.currency.ident}/user/{caller_ident}"
            ),
            "X-Client-Features": "wallet/0",
        }
        http_request.future_response.headers = {}
        collection = self.env["lokavaluto.private.services"].with_user(user).browse(1)
        with collection.work_on("res.partner.backend") as work:
            service = work.component(usage="wallet")
            with patch.object(svc, "request", http_request):
                return service.archive(target_ident)

    def _module_installed(self, name):
        return bool(
            self.env["ir.module.module"].search(
                [("name", "=", name), ("state", "=", "installed")]
            )
        )

    def test_member_cannot_archive_other_member_wallet(self):
        mallory, _own_wallet = self._member("mallory", "666")
        _victim, victim_wallet = self._member("victim", "777")

        if self._module_installed("lcc_comchain_base"):
            ## lcc_comchain_base authenticates every caller, Cyclos ones
            ## included, and its ``_archive_wallet`` requires comchain
            ## permissions, which a Cyclos wallet never has.
            with self.assertLogs(
                "odoo.addons.lcc_comchain_base.services.wallet_services", "WARNING"
            ) as logs, self.assertRaises(AccessDenied):
                self._archive_as(mallory, "666", "777")
            self.assertIn(
                "archive denied: caller lacks set_property/set_admin",
                "\n".join(logs.output),
            )
        else:
            ## Without it, no backend identifies a Cyclos caller's currency.
            with self.assertRaisesRegex(MissingError, "No backend configured"):
                self._archive_as(mallory, "666", "777")

        victim_wallet.invalidate_recordset()
        self.assertTrue(victim_wallet.active)
        self.assertEqual(victim_wallet.cyclos_status, "active")
