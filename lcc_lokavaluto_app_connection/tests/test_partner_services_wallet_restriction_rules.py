from odoo.exceptions import AccessDenied

from odoo.addons.component.tests.common import TransactionComponentCase
from ..datamodel.partner_info import PartnerCheckTransaction


class TestPartnerService(TransactionComponentCase):
    def setUp(self):
        super().setUp()

        self.ResUsers = self.env["res.users"]
        self.ResPartner = self.env["res.partner"]
        self.ResWallet = self.env["res.wallet"]
        self.WalletRestrictionRule = self.env["wallet.restriction.rule"]
        self.ResAltCurrency = self.env["res.alt.currency"]

        self.currencyA = self.ResAltCurrency.create(
            {"name": "Currency A", "ident": "currencyA", "active": True, "engine": "foo"}
        )
        self.currencyB = self.ResAltCurrency.create(
            {"name": "Currency B", "ident": "currencyB", "active": True, "engine": "foo"}
        )

        self.sender_user = self.ResUsers.create({"name": "Sender", "login": "foo"})
        self.sender = self.sender_user.partner_id
        self.sender_wallet = self.ResWallet.create(
            {
                "partner_id": self.sender.id,
                "name": "foo:sender",
                "ident": "sender",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )

        self.recipient_allowed = self.ResPartner.create({"name": "Allowed Recipient"})
        self.recipient_allowed_wallet = self.ResWallet.create(
            {
                "partner_id": self.recipient_allowed.id,
                "name": "foo:allowed_recipient",
                "ident": "allowed_recipient",
                "alt_currency_id": self.currencyA.id,
            }
        )
        self.recipient_not_allowed = self.ResPartner.create(
            {"name": "Not Allowed Recipient"}
        )
        self.recipient_not_allowed_wallet = self.ResWallet.create(
            {
                "partner_id": self.recipient_not_allowed.id,
                "name": "foo:not_allowed_recipient",
                "ident": "not_allowed_recipient",
                "alt_currency_id": self.currencyA.id,
            }
        )

        self.sender_to_allowed_recipient_get_params = PartnerCheckTransaction(
            sender_wallet_ident=self.sender_wallet.name,
            recipient_wallet_ident=self.recipient_allowed_wallet.name,
        )

        self.sender_to_not_allowed_recipient_get_params = PartnerCheckTransaction(
            sender_wallet_ident=self.sender_wallet.name,
            recipient_wallet_ident=self.recipient_not_allowed_wallet.name,
        )

    def test_is_transaction_allowed(self):
        self.WalletRestrictionRule.create(
            {
                "name": "Test Rule",
                "sender_wallet_domain": "[('name', '=', 'foo:sender')]",
                "recipient_wallet_domain": "[('name', '=', 'foo:allowed_recipient')]",
            }
        )
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            # Notice : I did not understand which model I should put in work_on() argument
            service = work.component(usage="partner")
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_allowed_recipient_get_params
            )
            self.assertTrue(result)
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_not_allowed_recipient_get_params
            )
            self.assertFalse(result)

    def test_check_transaction_is_always_allowed_if_no_rule_found(self):
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_allowed_recipient_get_params
            )
            self.assertTrue(result)
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_not_allowed_recipient_get_params
            )
            self.assertTrue(result)

    def test_only_first_matching_rule_is_applied(self):
        rule = self.WalletRestrictionRule.create(
            {
                "name": "Test Rule",
                "sender_wallet_domain": "[('name', '=', 'foo:sender')]",
                "recipient_wallet_domain": "[('name', '=', 'foo:allowed_recipient')]",
            }
        )
        first_matching_rule = self.WalletRestrictionRule.create(
            {
                "sequence": rule.sequence - 1,
                "name": "First Matching Rule",
                "sender_wallet_domain": "[('name', '=', 'foo:sender')]",
                "recipient_wallet_domain": "[('name', '=', 'foo:not_allowed_recipient')]",
                # Notice that in this test we allow the Not Allowed Recipient
            }
        )

        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_allowed_recipient_get_params
            )
            self.assertFalse(result)
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_not_allowed_recipient_get_params
            )
            self.assertTrue(result)

    def test_rule_allowing_all_senders(self):
        self.WalletRestrictionRule.create(
            {
                "name": "Test Rule",
                "sender_wallet_domain": None,
                "recipient_wallet_domain": "[('name', '=', 'foo:allowed_recipient')]",
            }
        )

        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_allowed_recipient_get_params
            )
            self.assertTrue(result)
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=self.sender_to_not_allowed_recipient_get_params
            )
            self.assertFalse(result)

        another_sender_user = self.ResUsers.create(
            {"name": "Another Sender", "login": "bar"}
        )
        another_sender_wallet = self.ResWallet.create(
            {
                "partner_id": another_sender_user.partner_id.id,
                "name": "foo:anothersender",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )

        another_sender_to_allowed_recipient_get_params = PartnerCheckTransaction(
            sender_wallet_ident=another_sender_wallet.name,
            recipient_wallet_ident=self.recipient_allowed_wallet.name,
        )
        another_sender_to_not_allowed_recipient_get_params = PartnerCheckTransaction(
            sender_wallet_ident=another_sender_wallet.name,
            recipient_wallet_ident=self.recipient_not_allowed_wallet.name,
        )

        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(another_sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=another_sender_to_allowed_recipient_get_params
            )
            self.assertTrue(result)
            result = service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=another_sender_to_not_allowed_recipient_get_params
            )
            self.assertFalse(result)

    # ── Sender wallet resolution ────────────────────────────────

    def _is_transaction_allowed(self, sender_wallet_ident, recipient_wallet_ident=None):
        recipient_wallet_ident = (
            recipient_wallet_ident or self.recipient_not_allowed_wallet.name
        )
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.sender_user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            return service.is_transaction_allowed(
                partner_is_transaction_allowed_get_params=PartnerCheckTransaction(
                    sender_wallet_ident=sender_wallet_ident,
                    recipient_wallet_ident=recipient_wallet_ident,
                )
            )

    def _create_restrictive_rule(self, sender_wallet):
        return self.WalletRestrictionRule.create(
            {
                "name": "Restrict sender",
                "sender_wallet_domain": f"[('id', '=', {sender_wallet.id})]",
                "recipient_wallet_domain": "[('name', '=', 'foo:allowed_recipient')]",
            }
        )

    def test_is_transaction_allowed_uses_the_named_sender_wallet(self):
        """With two wallets in one currency, the named wallet's rule applies."""
        professional_wallet = self.ResWallet.create(
            {
                "partner_id": self.sender.id,
                "name": "foo:sender_pro",
                "ident": "sender_pro",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )
        self._create_restrictive_rule(self.sender_wallet)

        self.assertFalse(self._is_transaction_allowed(self.sender_wallet.name))
        self.assertTrue(self._is_transaction_allowed(professional_wallet.name))

    def test_is_transaction_allowed_accepts_wallet_uri(self):
        self._create_restrictive_rule(self.sender_wallet)

        self.assertFalse(self._is_transaction_allowed(self.sender_wallet.uri))
        self.assertTrue(
            self._is_transaction_allowed(
                self.sender_wallet.uri,
                self.recipient_allowed_wallet.name,
            )
        )

    def test_is_transaction_allowed_refuses_unknown_sender_wallet(self):
        with self.assertRaises(AccessDenied):
            self._is_transaction_allowed("foo:unknown")

    def test_is_transaction_allowed_refuses_wallet_of_another_user(self):
        self._create_restrictive_rule(self.sender_wallet)
        other_user = self.ResUsers.create({"name": "Other", "login": "other"})
        other_wallet = self.ResWallet.create(
            {
                "partner_id": other_user.partner_id.id,
                "name": "foo:other",
                "ident": "other",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )

        with self.assertRaises(AccessDenied):
            self._is_transaction_allowed(other_wallet.name)

    def test_is_transaction_allowed_refuses_inactive_sender_wallet(self):
        self.sender_wallet.status = "to_confirm"

        with self.assertRaises(AccessDenied):
            self._is_transaction_allowed(self.sender_wallet.name)

    def _create_sender_wallet_in_currency_B(self):
        """Same address as the sender wallet, registered in currency B."""
        return self.ResWallet.create(
            {
                "partner_id": self.sender.id,
                "name": self.sender_wallet.name,
                "ident": self.sender_wallet.ident,
                "alt_currency_id": self.currencyB.id,
                "status": "active",
            }
        )

    def test_is_transaction_allowed_refuses_ambiguous_wallet_name(self):
        """A name matching two wallets is refused with HTTP 403, never 404.

        LokAPI reads a 404 from this endpoint as "feature not supported"
        and allows the transaction.
        """
        self._create_sender_wallet_in_currency_B()

        with self.assertRaises(AccessDenied):
            self._is_transaction_allowed(self.sender_wallet.name)

    def test_is_transaction_allowed_uses_currency_specific_wallet_uri(self):
        sender_wallet_B = self._create_sender_wallet_in_currency_B()
        # Recipients are still resolved by name: keep this name unique
        recipient_not_allowed_wallet_B = self.ResWallet.create(
            {
                "partner_id": self.recipient_not_allowed.id,
                "name": "foo:not_allowed_recipient_B",
                "ident": "not_allowed_recipient_B",
                "alt_currency_id": self.currencyB.id,
            }
        )
        self._create_restrictive_rule(sender_wallet_B)

        self.assertFalse(
            self._is_transaction_allowed(
                sender_wallet_B.uri,
                recipient_not_allowed_wallet_B.name,
            )
        )
        self.assertTrue(self._is_transaction_allowed(self.sender_wallet.uri))

    def test_is_transaction_allowed_refuses_duplicate_wallet_uri(self):
        """Duplicate records for one URI are refused, not resolved to the first."""
        self.ResWallet.create(
            {
                "partner_id": self.sender.id,
                "name": "foo:sender_duplicate",
                "ident": self.sender_wallet.ident,
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )

        with self.assertRaises(AccessDenied):
            self._is_transaction_allowed(self.sender_wallet.uri)
