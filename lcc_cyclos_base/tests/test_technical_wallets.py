from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

WALLET_MODULE = "odoo.addons.lcc_cyclos_base.models.wallet"


@tagged("technical_wallets")
class TestCyclosTechnicalWallets(TransactionCase):
    """The Cyclos debit wallet is resolved in the currency it serves."""

    def setUp(self):
        super().setUp()
        self.Wallet = self.env["res.wallet"]
        self.env["reconversion.rule"].search([]).unlink()
        self.currency = self._currency("cyclost")
        self.other_currency = self._currency("cyclosother")
        self.safe_partner = self.env["res.users"].create(
            {"name": "Debit", "login": "cyclos-debit"}
        ).partner_id
        self.other_safe = self._wallet(self.safe_partner, self.other_currency, "a5")
        self.safe = self._wallet(self.safe_partner, self.currency, "f5")
        for currency in (self.currency, self.other_currency):
            currency.cyclos_debit_wallet_partner = self.safe_partner
        self.user_partner = self.env["res.partner"].create({"name": "Alice"})
        self.user_wallet = self._wallet(self.user_partner, self.currency, "u1")
        self.env["reconversion.rule"].create(
            {
                "name": "Reconversion of u1",
                "wallet_domain": f"[('id', '=', {self.user_wallet.id})]",
                "is_reconversion_allowed": True,
            }
        )

    def _currency(self, ident):
        return self.env["res.alt.currency"].create(
            {
                "name": ident,
                "ident": ident,
                "active": True,
                "engine": "cyclos",
                "cyclos_server_url": f"https://{ident}.example.org/api",
            }
        )

    def _wallet(self, partner, currency, ident):
        return self.Wallet.create(
            {
                "name": f"cyclos:{ident}",
                "alt_currency_id": currency.id,
                "partner_id": partner.id,
                "cyclos_id": ident,
                "ident": ident,
                "cyclos_status": "active",
            }
        )

    def test_safe_wallet_of_each_currency(self):
        self.assertEqual(self.currency._get_safe_wallet(), self.safe)
        self.assertEqual(self.other_currency._get_safe_wallet(), self.other_safe)

    def test_credentials_list_only_the_safe_wallet_of_the_currency(self):
        data = self.user_wallet.get_wallet_json_data()
        self.assertEqual(
            data["safe_wallet_recipient"]["monujo_backends"],
            {"cyclos:cyclost": ["f5"]},
        )

    def test_credentials_without_safe_wallet_when_it_is_ambiguous(self):
        extra = self._wallet(self.user_partner, self.currency, "f6")
        self.env.cr.execute(
            "UPDATE res_wallet SET partner_id = %s WHERE id = %s",
            (self.safe_partner.id, extra.id),
        )
        self.env.invalidate_all()
        with self.assertLogs(WALLET_MODULE, level="ERROR") as logs:
            data = self.user_wallet.get_wallet_json_data()
        self.assertNotIn("safe_wallet_recipient", data)
        self.assertIn("has several wallets in currency cyclost", logs.output[0])

    def test_second_wallet_of_the_debit_partner_is_refused(self):
        with self.assertRaisesRegex(ValidationError, "cannot have several wallets"):
            with self.env.cr.savepoint():
                self._wallet(self.safe_partner, self.currency, "f7")
        self._wallet(self.user_partner, self.currency, "u2")
        with self.assertRaisesRegex(ValidationError, "cannot have several wallets"):
            with self.env.cr.savepoint():
                self.currency.cyclos_debit_wallet_partner = self.user_partner
