from odoo import Command
from odoo.exceptions import AccessError, UserError

from .common import ComchainTestCase

SECRET_FIELDS = ["comchain_wallet", "comchain_wallet_pwd"]


class TestTechnicalWalletAccess(ComchainTestCase):
    """Technical wallets (Safe Wallet, Odoo Wallet) are only readable by
    Settings administrators and wallet full managers."""

    def setUp(self):
        super().setUp()
        Partner = self.env["res.partner"]
        self.safe_partner, self.odoo_partner, self.old_odoo_partner = Partner.create(
            [{"name": "Safe Wallet"}, {"name": "Odoo Wallet"}, {"name": "Old Odoo Wallet"}]
        )
        self.comchain_currency.write(
            {
                "safe_wallet_partner_id": self.safe_partner.id,
                "odoo_wallet_partner_id": self.odoo_partner.id,
            }
        )
        ## An archived currency keeps its technical wallets and their keys.
        self.archived_currency = self.comchain_currency.copy(
            {
                "name": "Archived Comchain",
                "ident": "archivedcomchain",
                "active": False,
                "odoo_wallet_partner_id": self.old_odoo_partner.id,
            }
        )
        Backend = self.env["res.partner.backend"]
        self.safe_wallet = self._technical_wallet(self.safe_partner, "0x5afe")
        self.odoo_wallet = self._technical_wallet(
            self.odoo_partner, "0x0d00", comchain_wallet_pwd="secret"
        )
        self.archived_odoo_wallet = self._technical_wallet(
            self.odoo_partner, "0x0d01", comchain_wallet_pwd="old-secret", active=False
        )
        self.old_currency_wallet = self._technical_wallet(
            self.old_odoo_partner, "0x01d0", comchain_wallet_pwd="older-secret"
        )
        self.technical_wallets = Backend.with_context(active_test=False).browse(
            [
                self.safe_wallet.id,
                self.odoo_wallet.id,
                self.archived_odoo_wallet.id,
                self.old_currency_wallet.id,
            ]
        )

        self.member = self._make_user_and_wallet(
            "member", addr="0xmember", comchain_wallet='"member json"'
        )
        self.member.user.write(
            {"groups_id": [Command.set([self.env.ref("base.group_portal").id])]}
        )
        self.portal = self._make_user_with_groups("portal", "base.group_portal")
        self.internal = self._make_user_with_groups("internal", "base.group_user")
        self.accounts_manager = self._make_user_with_groups(
            "accounts",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
        )
        self.full_manager = self._make_user_with_groups(
            "full",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_full_manager",
        )
        self.admin = self._make_user_with_groups("admin", "base.group_system")

    def _technical_wallet(self, partner, addr, **kw):
        vals = {
            "partner_id": partner.id,
            "name": f"comchain:{addr}",
            "ident": addr,
            "alt_currency_id": self.comchain_currency.id,
            "comchain_type": "0",
            "comchain_status": "active",
            "comchain_wallet": f'"{addr} json"',
        }
        vals.update(kw)
        return self.env["res.partner.backend"].create(vals)

    def _make_user_with_groups(self, login, *group_xmlids):
        return self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"technical_wallet_test_{login}",
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ],
            }
        )

    def _restricted_users(self):
        return {
            "public": self.env.ref("base.public_user"),
            "portal": self.portal,
            "member": self.member.user,
            "internal": self.internal,
            "accounts_manager": self.accounts_manager,
        }

    def test_full_manager_fixture_is_not_admin(self):
        self.assertTrue(
            self.full_manager.has_group(
                "lcc_lokavaluto_app_connection.group_wallet_full_manager"
            )
        )
        self.assertFalse(self.full_manager.has_group("base.group_system"))

    def test_restricted_users_cannot_find_technical_wallets(self):
        for label, user in self._restricted_users().items():
            with self.subTest(user=label):
                Backend = (
                    self.env["res.partner.backend"]
                    .with_user(user)
                    .with_context(active_test=False)
                )
                found = Backend.search([("id", "in", self.technical_wallets.ids)])
                self.assertFalse(found)
                rows = Backend.search_read([], ["partner_id"])
                self.assertFalse(
                    {row["id"] for row in rows} & set(self.technical_wallets.ids)
                )
                groups = Backend.read_group([], ["partner_id"], ["partner_id"])
                self.assertFalse(
                    {g["partner_id"][0] for g in groups if g["partner_id"]}
                    & {
                        self.safe_partner.id,
                        self.odoo_partner.id,
                        self.old_odoo_partner.id,
                    }
                )

    def test_restricted_users_cannot_read_technical_wallets(self):
        for label, user in self._restricted_users().items():
            for wallet in self.technical_wallets:
                with self.subTest(user=label, wallet=wallet.ident):
                    with self.assertRaises(AccessError):
                        wallet.with_user(user).read(SECRET_FIELDS)

    def test_restricted_users_cannot_export_technical_secrets(self):
        """Exports through related paths do not leak the secrets."""
        paths = {
            "res.partner": (
                self.safe_partner | self.odoo_partner,
                ["lcc_backend_ids/comchain_wallet", "lcc_backend_ids/comchain_wallet_pwd"],
            ),
            "res.alt.currency": (
                self.comchain_currency,
                [
                    "safe_wallet_partner_id/lcc_backend_ids/comchain_wallet",
                    "odoo_wallet_partner_id/lcc_backend_ids/comchain_wallet",
                    "odoo_wallet_partner_id/lcc_backend_ids/comchain_wallet_pwd",
                ],
            ),
        }
        secrets = {
            w.comchain_wallet for w in self.technical_wallets
        } | {w.comchain_wallet_pwd for w in self.technical_wallets if w.comchain_wallet_pwd}
        for label, user in self._restricted_users().items():
            for model, (records, fields) in paths.items():
                with self.subTest(user=label, model=model):
                    with self.assertRaisesRegex(UserError, "don't have the rights to export data"):
                        records.with_user(user).export_data(fields)

        exporter = self._make_user_with_groups(
            "exporter", "base.group_user", "base.group_allow_export"
        )
        ordinary = self.member.user.partner_id.with_user(exporter)
        self.assertIn(["0xmember"], ordinary.export_data(["lcc_backend_ids/ident"])["datas"])
        for model, (records, fields) in paths.items():
            with self.subTest(user="exporter", model=model):
                try:
                    data = records.with_user(exporter).export_data(fields)["datas"]
                except AccessError:
                    continue
                self.assertFalse({cell for row in data for cell in row} & secrets)

    def test_ordinary_wallets_stay_readable(self):
        member_wallet = self.member.wallet
        own = member_wallet.with_user(self.member.user).read(["comchain_wallet"])
        self.assertEqual(own[0]["comchain_wallet"], '"member json"')
        for user in (self.portal, self.internal, self.accounts_manager):
            with self.subTest(user=user.login):
                self.assertEqual(
                    member_wallet.with_user(user).read(["ident"])[0]["ident"],
                    "0xmember",
                )

    def test_privileged_users_read_technical_wallet_password(self):
        for user in (self.full_manager, self.admin):
            with self.subTest(user=user.login):
                rows = self.odoo_wallet.with_user(user).read(["comchain_wallet_pwd"])
                self.assertEqual(rows[0]["comchain_wallet_pwd"], "secret")

    def test_signer_selection_is_unchanged(self):
        """The Odoo Wallet used to sign is still the active technical wallet."""
        for user in (self.env.ref("base.user_root"), self.full_manager, self.admin):
            with self.subTest(user=user.login):
                currency = self.comchain_currency.with_user(user)
                self.assertEqual(
                    currency.odoo_wallet_partner_id.lcc_backend_ids[:1],
                    self.odoo_wallet.with_user(user),
                )
