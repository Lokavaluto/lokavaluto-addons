from .common import ComchainTestCase


class TestBackendCredentialsReconversion(ComchainTestCase):
    """The safe wallet of a currency with several wallets of one user."""

    def setUp(self):
        super().setUp()
        safe = self._make_user_and_wallet(
            "safe", addr="0xsafe", comchain_wallet='"safe"'
        )
        self.comchain_currency.safe_wallet_partner_id = safe.user.partner_id.id
        self.user = self._make_users("alice")
        self.wallet_a = self._make_comchain_wallet(
            self.user, addr="0xa", comchain_wallet='"a"'
        )
        self.wallet_b = self._make_comchain_wallet(
            self.user, addr="0xb", comchain_wallet='"b"'
        )

    def _allow_reconversion(self, wallet):
        self.env["reconversion.rule"].create(
            {
                "name": f"Reconversion of {wallet.name}",
                "wallet_domain": f"[('id', '=', {wallet.id})]",
                "is_reconversion_allowed": True,
            }
        )

    def _credentials(self):
        [entry] = self.user.partner_id.get_partner_wallets_credentials()
        return entry

    def _reconverting_wallets(self, entry):
        return [
            account["wallet"]
            for account in entry["accounts"]
            if "reconvert" in account["authorized_actions"]
        ]

    def test_safe_wallet_kept_when_only_the_second_wallet_may_reconvert(self):
        self._allow_reconversion(self.wallet_b)

        entry = self._credentials()

        self.assertIn("safe_wallet_recipient", entry)
        self.assertEqual(self._reconverting_wallets(entry), ["b"])

    def test_safe_wallet_kept_when_only_the_first_wallet_may_reconvert(self):
        self._allow_reconversion(self.wallet_a)

        entry = self._credentials()

        self.assertIn("safe_wallet_recipient", entry)
        self.assertEqual(self._reconverting_wallets(entry), ["a"])

    def test_no_safe_wallet_when_no_wallet_may_reconvert(self):
        entry = self._credentials()

        self.assertNotIn("safe_wallet_recipient", entry)
        self.assertEqual(self._reconverting_wallets(entry), [])
