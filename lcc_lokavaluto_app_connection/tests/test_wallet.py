from types import SimpleNamespace

from odoo.exceptions import MissingError, ValidationError
from odoo.tests.common import TransactionCase


class TestWalletGetByUri(TransactionCase):
    """Test res.wallet.get_by_uri."""

    def setUp(self):
        super().setUp()
        currency_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Test Currency",
                "ident": "testcurrency",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": currency_product.id,
            }
        )

    ## Helpers

    def _make_user_and_wallet(self, login, addr=None):
        if addr is None:
            addr = f"0x{login}"
        user = self.env["res.users"].create(
            {"name": login.capitalize(), "login": login}
        )
        wallet = self.env["res.wallet"].create(
            {
                "partner_id": user.partner_id.id,
                "name": f"foo:{addr}",
                "ident": addr,
                "alt_currency_id": self.currency.id,
            }
        )
        wallet.status = "active"
        return SimpleNamespace(user=user, wallet=wallet)

    ## Tests

    def test_get_by_uri_returns_wallet(self):
        alice = self._make_user_and_wallet("alice")
        uri = f"{self.currency.uri}/wallet/0xalice"
        wallet = self.env["res.wallet"].get_by_uri(uri)
        self.assertEqual(wallet.id, alice.wallet.id)

    def test_get_by_uri_unknown_currency(self):
        self._make_user_and_wallet("alice")
        with self.assertRaises(MissingError):
            self.env["res.wallet"].get_by_uri(
                "foo://nonexistent/wallet/0xalice"
            )

    def test_get_by_uri_unknown_wallet(self):
        self._make_user_and_wallet("alice")
        with self.assertRaises(MissingError):
            self.env["res.wallet"].get_by_uri(
                f"{self.currency.uri}/wallet/0xnonexistent"
            )

    def test_get_by_uri_malformed(self):
        self._make_user_and_wallet("alice")
        with self.assertRaises(MissingError):
            self.env["res.wallet"].get_by_uri("garbage")


class TestGetAuthorizedActionsReconvert(TransactionCase):
    """Test ``reconvert`` action contribution in ``get_authorized_actions``.

    Base ``get_authorized_actions()`` contributes ``reconvert`` when
    ``is_reconversion_allowed`` is True.  Eligibility is driven by the
    ``reconversion.rule`` table (first-match-wins, default False).

    ``reconvert`` is a *user action*, not an admin action: it must
    never trigger the ``ANY_ADMIN_ACTION`` gate by itself.  That
    invariant is covered by separate tests at the service layer.
    """

    def setUp(self):
        super().setUp()
        currency_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Test Currency",
                "ident": "testcurrency",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": currency_product.id,
            }
        )
        ## Purge any pre-existing rules (from prior manual seeding or
        ## earlier test runs on the same DB) so first-match-wins is
        ## deterministic.  TransactionCase rolls this back on teardown.
        self.env["reconversion.rule"].search([]).unlink()

    def _make_wallet(self, login="alice"):
        user = self.env["res.users"].create(
            {"name": login.capitalize(), "login": login}
        )
        wallet = self.env["res.wallet"].create(
            {
                "partner_id": user.partner_id.id,
                "name": f"foo:0x{login}",
                "ident": f"0x{login}",
                "alt_currency_id": self.currency.id,
            }
        )
        wallet.status = "active"
        return wallet

    def _make_rule(self, name, allowed, sequence=10, wallet_domain="[]"):
        return self.env["reconversion.rule"].create(
            {
                "name": name,
                "sequence": sequence,
                "active": True,
                "wallet_domain": wallet_domain,
                "is_reconversion_allowed": allowed,
            }
        )

    def test_returns_empty_when_no_rule_matches(self):
        """Default: no rules → ``reconvert`` not included."""
        wallet = self._make_wallet()
        self.assertEqual(wallet.get_authorized_actions(), [])

    def test_returns_reconvert_when_matching_rule_allows(self):
        """Rule allowing reconversion → ``reconvert`` present."""
        wallet = self._make_wallet()
        self._make_rule("allow-all", allowed=True)
        self.assertIn("reconvert", wallet.get_authorized_actions())

    def test_omits_reconvert_when_matching_rule_denies(self):
        """Rule explicitly denying → no ``reconvert``."""
        wallet = self._make_wallet()
        self._make_rule("deny-all", allowed=False)
        self.assertNotIn("reconvert", wallet.get_authorized_actions())

    def test_first_matching_rule_wins_deny_over_allow(self):
        """Earlier-sequence deny rule shadows later allow rule."""
        wallet = self._make_wallet()
        self._make_rule("deny-first", allowed=False, sequence=1)
        self._make_rule("allow-second", allowed=True, sequence=2)
        self.assertNotIn("reconvert", wallet.get_authorized_actions())

    def test_first_matching_rule_wins_allow_over_deny(self):
        """Earlier-sequence allow rule shadows later deny rule."""
        wallet = self._make_wallet()
        self._make_rule("allow-first", allowed=True, sequence=1)
        self._make_rule("deny-second", allowed=False, sequence=2)
        self.assertIn("reconvert", wallet.get_authorized_actions())

    def test_inactive_rule_is_ignored(self):
        """Inactive rules do not participate in eligibility."""
        wallet = self._make_wallet()
        rule = self._make_rule("inactive-allow", allowed=True)
        rule.active = False
        self.assertNotIn("reconvert", wallet.get_authorized_actions())

    def test_wallet_domain_filters_match(self):
        """Rule with a non-matching domain does not apply."""
        wallet = self._make_wallet("alice")
        self._make_rule(
            "narrow",
            allowed=True,
            wallet_domain="[('ident', '=', '0xnoone')]",
        )
        self.assertNotIn("reconvert", wallet.get_authorized_actions())

    def test_returns_sorted_list(self):
        """``get_authorized_actions`` returns a sorted list (stable API)."""
        wallet = self._make_wallet()
        self._make_rule("allow-all", allowed=True)
        actions = wallet.get_authorized_actions()
        self.assertEqual(actions, sorted(actions))


class TestPaymentRequestAllowedRule(TransactionCase):
    """Test payment.request.allowed.rule computed field on wallet."""

    def setUp(self):
        super().setUp()
        currency_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Test Currency",
                "ident": "testcurrency",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": currency_product.id,
            }
        )
        self.PaymentRequestAllowedRule = self.env["payment.request.allowed.rule"]
        self.ResWallet = self.env["res.wallet"]

    def _make_wallet(self, name="foo:testwallet", ident="testwallet"):
        partner = self.env["res.partner"].create({"name": name})
        return self.ResWallet.create(
            {
                "partner_id": partner.id,
                "name": name,
                "ident": ident,
                "alt_currency_id": self.currency.id,
            }
        )

    def _create_payment_request_allowed_rule(
        self,
        wallet_domain="[]",
        is_payment_request_allowed=True,
        sequence=None,
        active=True,
    ):
        vals = {
            "name": "Test Rule",
            "active": active,
            "wallet_domain": wallet_domain,
            "is_payment_request_allowed": is_payment_request_allowed,
        }
        if sequence is not None:
            vals["sequence"] = sequence
        return self.PaymentRequestAllowedRule.create(vals)

    def test_default_is_not_allowed(self):
        """When no rule exists, is_payment_request_allowed is False."""
        wallet = self._make_wallet()
        self.assertFalse(wallet.is_payment_request_allowed)

    def test_allowed_by_rule(self):
        """A matching rule can allow payment requests."""
        self._create_payment_request_allowed_rule()
        wallet = self._make_wallet()
        self.assertTrue(wallet.is_payment_request_allowed)

    def test_blocked_by_rule(self):
        """A matching rule can block payment requests."""
        self._create_payment_request_allowed_rule(
            is_payment_request_allowed=False,
        )
        wallet = self._make_wallet()
        self.assertFalse(wallet.is_payment_request_allowed)

    def test_first_matching_rule_wins(self):
        """Rules are ordered by sequence; the first match applies."""
        self._create_payment_request_allowed_rule(
            sequence=0,
            is_payment_request_allowed=False,
        )
        self._create_payment_request_allowed_rule(
            sequence=10,
        )
        wallet = self._make_wallet()
        # First matching rule (sequence 0) says False
        self.assertFalse(wallet.is_payment_request_allowed)

    def test_rule_with_specific_domain(self):
        """Only wallets matching the domain are affected."""
        self._create_payment_request_allowed_rule(
            wallet_domain="[('name', '=', 'foo:target')]",
            is_payment_request_allowed=False,
        )
        target_wallet = self._make_wallet(name="foo:target", ident="target")
        other_wallet = self._make_wallet(name="foo:other", ident="other")
        self.assertFalse(target_wallet.is_payment_request_allowed)
        # Other wallet keeps default (False) since no rule matches it
        self.assertFalse(other_wallet.is_payment_request_allowed)

    def test_rule_with_specific_domain_allows(self):
        """A rule can explicitly allow a targeted wallet."""
        self._create_payment_request_allowed_rule(
            wallet_domain="[('name', '=', 'foo:premium')]",
        )
        premium_wallet = self._make_wallet(name="foo:premium", ident="premium")
        other_wallet = self._make_wallet(name="foo:basic", ident="basic")
        self.assertTrue(premium_wallet.is_payment_request_allowed)
        self.assertFalse(other_wallet.is_payment_request_allowed)

    def test_inactive_rule_is_ignored(self):
        """Inactive rules are skipped."""
        self._create_payment_request_allowed_rule(
            active=False,
            is_payment_request_allowed=False,
        )
        wallet = self._make_wallet()
        # No active rule matches -> default is False
        self.assertFalse(wallet.is_payment_request_allowed)


class TestWalletLabel(TransactionCase):
    """Test the wallet label set by its owner."""

    def setUp(self):
        super().setUp()
        currency_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        currency = self.env["res.alt.currency"].create(
            {
                "name": "Test Currency",
                "ident": "testcurrency",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": currency_product.id,
            }
        )
        user = self.env["res.users"].create({"name": "Alice", "login": "alice"})
        self.wallet = self.env["res.wallet"].create(
            {
                "partner_id": user.partner_id.id,
                "name": "foo:alice",
                "ident": "alice",
                "alt_currency_id": currency.id,
            }
        )

    def test_label_is_sent_with_the_wallet_data(self):
        self.wallet.label = "Shop"

        account = self.wallet.get_wallet_json_data()["accounts"][0]

        self.assertEqual(account["label"], "Shop")

    def test_missing_label_is_sent_empty(self):
        account = self.wallet.get_wallet_json_data()["accounts"][0]

        self.assertEqual(account["label"], "")

    def test_label_length_is_limited(self):
        self.wallet.label = "x" * 30
        with self.assertRaisesRegex(ValidationError, r"\[label-too-long\]"):
            self.wallet.label = "x" * 31

    ## Wallet name rules. Keep these lists in line with LokAPI's
    ## ``walletLabel.ts`` tests: both sides apply the same rules.

    def _sibling(self, label=None, partner=None, currency=None, active=True):
        vals = {
            "partner_id": (partner or self.wallet.partner_id).id,
            "name": f"foo:sibling{len(self.env['res.wallet'].search([]))}",
            "alt_currency_id": (currency or self.wallet.alt_currency_id).id,
            "active": active,
        }
        if label is not None:
            vals["label"] = label
        return self.env["res.wallet"].create(vals)

    def test_label_is_normalised_when_stored(self):
        for written, stored in (
            ("  Shop   One ", "Shop One"),
            ("Shop\tOne", "Shop One"),
            ("Cafe\u0301", "Caf\u00e9"),
            ("L\u2019atelier", "L'atelier"),
            ("   ", False),
            ("", False),
        ):
            with self.subTest(written=written):
                self.wallet.label = written
                self.assertEqual(self.wallet.label, stored)
        self.assertEqual(self._sibling("  New   name ").label, "New name")

    def test_label_accepts_letters_digits_spaces_hyphens_and_apostrophes(self):
        for label in ("Shop", "Caf\u00e9 2", "Boutique \u00c9t\u00e9", "Wallet 12",
                      "\u041c\u0430\u0433\u0430\u0437\u0438\u043d", "x" * 30,
                      "a-b", "L'atelier", "Caf\u00e9-librairie", "Shop - Paris",
                      "Jo's 2"):
            with self.subTest(label=label):
                self.wallet.label = label
                self.assertEqual(self.wallet.label, label)

    def test_label_refuses_other_characters(self):
        for label in ("a/b", "a\\b", "a_b", 'a"b', "shop!", "a.b", "a,b", "a@b",
                      "a#b", "a&b", "(a)", "shop \U0001f600", "-shop", "shop-",
                      "'shop", "shop'", "-", "'", "a\u2013b", "a`b"):
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    ValidationError, r"\[label-invalid-characters\]"
                ):
                    with self.env.cr.savepoint():
                        self.wallet.label = label

    def test_label_is_unique_per_owner_in_a_currency(self):
        self.wallet.label = "Shop"
        for label in ("Shop", "shop", " SHOP "):
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    ValidationError, r"\[label-not-unique\]"
                ):
                    with self.env.cr.savepoint():
                        self._sibling(label)
        sibling = self._sibling("Savings")
        with self.assertRaisesRegex(ValidationError, r"\[label-not-unique\]"):
            with self.env.cr.savepoint():
                sibling.label = "SHOP"

    def test_label_may_be_used_again_in_another_currency(self):
        self.wallet.label = "Shop"
        other_currency = self.env["res.alt.currency"].create(
            {"name": "Other", "ident": "othercurrency", "engine": "foo"}
        )
        self.assertEqual(self._sibling("Shop", currency=other_currency).label, "Shop")
        with self.assertRaisesRegex(ValidationError, r"\[label-not-unique\]"):
            with self.env.cr.savepoint():
                self._sibling("shop", currency=other_currency)

    def test_label_uniqueness_ignores_other_owners_and_archived_wallets(self):
        self.wallet.label = "Shop"
        other_partner = self.env["res.partner"].create({"name": "Bob"})
        self.assertEqual(self._sibling("Shop", partner=other_partner).label, "Shop")
        archived = self._sibling("Old", active=False)
        self.assertEqual(self._sibling("Old").label, "Old")
        self.assertEqual(archived.label, "Old")

    def test_wallet_may_keep_its_own_name(self):
        self.wallet.label = "Shop"
        self.wallet.label = "shop"
        self.assertEqual(self.wallet.label, "shop")

    def test_several_unnamed_wallets_are_allowed(self):
        self.assertFalse(self.wallet.label)
        self.assertFalse(self._sibling().label)

    def test_names_saved_before_the_rules_survive_other_writes(self):
        """Only writing the name checks it: status changes still work."""
        self.wallet.label = "Shop"
        legacy = self._sibling("Savings")
        # A duplicate saved before the rules existed.
        self.env.cr.execute(
            "UPDATE res_wallet SET label = %s WHERE id = %s", ("Shop", legacy.id)
        )
        legacy.invalidate_recordset()
        legacy.active = False
        legacy.active = True
        self.assertEqual(legacy.label, "Shop")
