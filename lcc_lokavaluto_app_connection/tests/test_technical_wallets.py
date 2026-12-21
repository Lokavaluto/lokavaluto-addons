from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("technical_wallets")
class TestTechnicalWalletResolver(TransactionCase):
    """A technical wallet is the partner's single wallet in the currency."""

    def setUp(self):
        super().setUp()
        self.Wallet = self.env["res.wallet"]
        self.currency = self._create_currency("techa")
        self.other_currency = self._create_currency("techb")
        self.partner = self.env["res.partner"].create({"name": "Safe"})

    def _create_currency(self, ident):
        return self.env["res.alt.currency"].create(
            {"name": ident, "ident": ident, "active": True, "engine": "foo"}
        )

    def _create_wallet(self, currency, ident, partner=None, **vals):
        return self.Wallet.create(
            {
                "name": f"foo:{ident}",
                "ident": ident,
                "alt_currency_id": currency.id,
                "partner_id": (partner or self.partner).id,
                **vals,
            }
        )

    def _resolve(self, currency=None, partner=None):
        currency = currency or self.currency
        return currency._get_technical_wallet(
            self.partner if partner is None else partner, "safe wallet"
        )

    def test_returns_the_wallet_of_the_currency_in_any_address_order(self):
        """The wallet in another currency is never returned, whatever its name."""
        for other_ident, own_ident in (("aaaa", "zzzz"), ("zzzz", "aaaa")):
            with self.subTest(other=other_ident, own=own_ident):
                partner = self.env["res.partner"].create({"name": "Shared"})
                other = self._create_wallet(
                    self.other_currency, f"{other_ident}{partner.id}", partner
                )
                own = self._create_wallet(
                    self.currency, f"{own_ident}{partner.id}", partner
                )
                self.assertEqual(self._resolve(partner=partner), own)
                self.assertEqual(
                    self._resolve(self.other_currency, partner=partner), other
                )

    def test_no_partner_configured(self):
        with self.assertRaisesRegex(
            UserError, "No safe wallet partner is configured for currency techa"
        ):
            self._resolve(partner=self.env["res.partner"])

    def test_partner_without_wallet_in_the_currency(self):
        self._create_wallet(self.other_currency, "elsewhere")
        with self.assertRaisesRegex(
            UserError,
            rf"safe wallet partner Safe \(id: {self.partner.id}\) "
            r"has no wallet in currency techa",
        ):
            self._resolve()

    def test_partner_with_several_wallets_in_the_currency(self):
        self._create_wallet(self.currency, "first")
        self._create_wallet(self.currency, "second")
        with self.assertRaisesRegex(
            UserError,
            r"has several wallets in currency techa: foo:first, foo:second",
        ):
            self._resolve()

    def test_archived_wallet_is_ignored(self):
        own = self._create_wallet(self.currency, "own")
        self._create_wallet(self.currency, "old", active=False)
        self.assertEqual(self._resolve(), own)

    def test_inactive_status_is_returned_with_a_warning(self):
        own = self._create_wallet(self.currency, "own")
        self.assertNotEqual(own.status, "active")
        with self.assertLogs(
            "odoo.addons.lcc_lokavaluto_app_connection.models.res_alt_currency",
            level="WARNING",
        ) as logs:
            self.assertEqual(self._resolve(), own)
        self.assertIn("is not active", logs.output[0])

    def test_engine_without_safe_wallet(self):
        with self.assertRaisesRegex(UserError, "has no safe wallet for engine foo"):
            self.currency._get_safe_wallet()

    def test_ordinary_partner_keeps_several_wallets(self):
        """No technical partner for engine "foo": nothing is refused."""
        first = self._create_wallet(self.currency, "first")
        second = self._create_wallet(self.currency, "second")
        self.assertEqual(first.partner_id, second.partner_id)
