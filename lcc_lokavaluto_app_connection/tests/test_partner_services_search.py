from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessDenied, UserError

from odoo.addons.component.tests.common import TransactionComponentCase
from ..datamodel.partner_info import PartnerSearchInfo
from ..services import partner_services


class TestPartnerServiceSearchRecipients(TransactionComponentCase):
    def setUp(self):
        super().setUp()

        self.ResUsers = self.env["res.users"]
        self.ResPartner = self.env["res.partner"]
        self.ResWallet = self.env["res.wallet"]
        self.ResAltCurrency = self.env["res.alt.currency"]

        self.currency_unit_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currency__product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currencyA = self.ResAltCurrency.create(
            {
                "name": "Currency A",
                "ident": "currencyA",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": self.currency_unit_product.id
            }
        )
        self.currencyB = self.ResAltCurrency.create(
            {
                "name": "Currency B",
                "ident": "currencyB",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": self.currency_unit_product.id
            }
        )

        self.user_1 = self.ResUsers.create({"name": "John Doe", "login": "foo"})
        self.partner_1 = self.user_1.partner_id
        self.user_2 = self.ResUsers.create({"name": "Tintin", "login": "tintin"})
        self.partner_2 = self.user_2.partner_id
        self.partner_2.public_profile_id.email = "tintin@herge.be"
        self.user_3 = self.ResUsers.create({"name": "Capitaine Haddock", "login": "haddock"})
        self.partner_3 = self.user_3.partner_id
        self.partner_3.public_profile_id.email = "haddock@herge.be"

        # Create wallets
        self.wallet_A_1 = self.ResWallet.create(
            {
                "partner_id": self.partner_1.id,
                "name": "foo:15487589688745824",
                "ident": "15487589688745824",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )
        self.wallet_A_2 = self.ResWallet.create(
            {
                "partner_id": self.partner_2.id,
                "name": "foo:36fdqfldfqlkhfkqff",
                "ident": "36fdqfldfqlkhfkqff",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )
        self.wallet_A_3 = self.ResWallet.create(
            {
                "partner_id": self.partner_3.id,
                "name": "foo:fdn:qjdnq5f4qfjk",
                "ident": "qjdnq5f4qfjk",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
            }
        )
        self.wallet_B_1 = self.ResWallet.create(
            {
                "partner_id": self.partner_1.id,
                "name": "foo:ugfvq;rueqv51qvrhvqr",
                "ident": "rueqv51qvrhvqr",
                "alt_currency_id": self.currencyB.id,
                "status": "active",
            }
        )
        self.wallet_B_2 = self.ResWallet.create(
            {
                "partner_id": self.partner_2.id,
                "name": "foo:tdfdsvqj656fdferf56vlrjq",
                "ident": "tdfdsvqj656fdferf56vlrjq",
                "alt_currency_id": self.currencyB.id,
                "status": "active",
            }
        )
        self.wallet_B_3 = self.ResWallet.create(
            {
                "partner_id": self.partner_3.id,
                "name": "foo:oaeuhf3ef6zfhlqr65fqs",
                "ident": "oaeuhf3ef6zfhlqr65fqs",
                "alt_currency_id": self.currencyB.id,
                "status": "active",
            }
        )

    def _get_service(self, user=None):
        """Helper to build a component service for the given user."""
        user = user or self.user_1
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(user)
            .browse(1)
        )
        with collection.work_on("res.wallet") as work:
            return work.component(usage="partner")

    # ── High-level search tests ──────────────────────────────

    def test_search_one_recipient(self):
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.user_1)
            .browse(1)
        )
        currency_A_backend_key = f"{self.currencyA.engine}:{self.currencyA.ident}"
        search_get_params = PartnerSearchInfo(
            value = "tintin",
            backend_keys = [currency_A_backend_key],
            offset = 0,
            limit = 30,
            order= "is_favorite desc name",
            sender_wallet_ident = self.wallet_A_1.name,
        )
        with collection.work_on("res.wallet") as work:
            # Notice : I did not understand which model I should put in work_on() argument
            service = work.component(usage="partner")
            result = service.search_recipients(
                recipients_search_info=search_get_params
            )

            self.assertEqual(result.get("count", False), 1)
            self.assertTrue(result.get("rows", False))
            row_1 = result["rows"][0]
            self.assertEqual(row_1.get("name", False), "Tintin")
            self.assertTrue(row_1.get("monujo_backends", False))
            row_1_monujo_backends = row_1["monujo_backends"]
            self.assertTrue(row_1_monujo_backends.get(currency_A_backend_key, False))
            monujo_backend_1 = row_1_monujo_backends[currency_A_backend_key][0]
            self.assertEqual(monujo_backend_1, self.wallet_A_2.ident)


    def test_search_two_recipients(self):
        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.user_1)
            .browse(1)
        )
        currency_A_backend_key = f"{self.currencyA.engine}:{self.currencyA.ident}"
        search_get_params = PartnerSearchInfo(
            value = "herge",
            backend_keys = [currency_A_backend_key],
            offset = 0,
            limit = 30,
            order= "is_favorite desc name",
            sender_wallet_ident = self.wallet_A_1.name,
        )
        with collection.work_on("res.wallet") as work:
            # Notice : I did not understand which model I should put in work_on() argument
            service = work.component(usage="partner")
            result = service.search_recipients(
                recipients_search_info=search_get_params
            )

            self.assertEqual(result.get("count", False), 2)
            self.assertTrue(result.get("rows", False))

            # Checks first row
            row_1 = result["rows"][0]
            self.assertEqual(row_1.get("name", False), "Tintin")
            self.assertTrue(row_1.get("monujo_backends", False))
            row_1_monujo_backends = row_1["monujo_backends"]
            self.assertTrue(row_1_monujo_backends.get(currency_A_backend_key, False))
            monujo_backend_1 = row_1_monujo_backends[currency_A_backend_key][0]
            self.assertEqual(monujo_backend_1, self.wallet_A_2.ident)

            # Checks second row
            row_2 = result["rows"][1]
            self.assertEqual(row_2.get("name", False), "Capitaine Haddock")
            self.assertTrue(row_2.get("monujo_backends", False))
            row_2_monujo_backends = row_2["monujo_backends"]
            self.assertTrue(row_2_monujo_backends.get(currency_A_backend_key, False))
            monujo_backend_2 = row_2_monujo_backends[currency_A_backend_key][0]
            self.assertEqual(monujo_backend_2, self.wallet_A_3.ident)

    # ── Tests for hide_in_search_results ────────────────────────

    def test_hide_in_search_results_excludes_wallet(self):
        """A partner whose wallet has hide_in_search_results=True must not appear."""
        # Mark Tintin's currency-A wallet as hidden from search
        self.wallet_A_2.hide_in_search_results = True

        collection = (
            self.env["lokavaluto.private.services"]
            .with_user(self.user_1)
            .browse(1)
        )
        currency_A_backend_key = f"{self.currencyA.engine}:{self.currencyA.ident}"
        search_get_params = PartnerSearchInfo(
            value="tintin",
            backend_keys=[currency_A_backend_key],
            offset=0,
            limit=30,
            order="is_favorite desc name",
            sender_wallet_ident=self.wallet_A_1.name,
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            result = service.search_recipients(
                recipients_search_info=search_get_params
            )

            self.assertEqual(result.get("count", False), 0)
            self.assertEqual(result.get("rows", []), [])

    # ── Tests for _build_search_recipients_domain ───────────────

    def test_build_search_recipients_domain_no_value(self):
        """Domain built without value/website_url filters."""
        service = self._get_service()
        currency_uris = [self.currencyA.uri]
        domain = service._build_search_recipients_domain(
            currency_uris=currency_uris,
        )
        self.assertIn(
            ("alt_currency_id", "in", [self.currencyA.id]),
            domain,
        )
        self.assertIn(
            ("partner_id.active", "=", True),
            domain,
        )

    def test_build_search_recipients_domain_with_value(self):
        """Domain built with value filter should include ilike clauses."""
        service = self._get_service()
        currency_uris = [self.currencyA.uri]
        domain = service._build_search_recipients_domain(
            currency_uris=currency_uris,
            value="tintin",
        )
        # The value should add multiple OR conditions
        self.assertIn(
            ("partner_id.public_profile_id.name", "ilike", "tintin"),
            domain,
        )

    def test_build_search_recipients_domain_with_extra_domain(self):
        """Extra domain clauses are appended."""
        service = self._get_service()
        currency_uris = [self.currencyA.uri]
        extra = [("status", "=", "active")]
        domain = service._build_search_recipients_domain(
            currency_uris=currency_uris,
            extra_domain=extra,
        )
        self.assertIn(("status", "=", "active"), domain)

    # ── Tests for _build_recipients_set ─────────────────────────

    def test_build_recipients_set_favorites_only_when_no_value(self):
        """Without a search value, only favorites are returned."""
        service = self._get_service()
        currency_uris = [self.currencyA.uri]
        # Mark user_2 (Tintin) as a favorite of user_1
        self.partner_2.write({"favorite_user_ids": [(4, self.user_1.id)]})

        domain = service._build_search_recipients_domain(
            currency_uris=currency_uris,
        )
        recipients = service._build_recipients_set(
            currency_uris=currency_uris,
            domain=domain,
            value="",
            order="partner_public_name asc",
        )
        # Only the favorite (Tintin) should appear
        self.assertEqual(len(recipients), 1)
        self.assertEqual(recipients[0].partner_id, self.partner_2)

    def test_build_recipients_set_favorites_first_with_value(self):
        """With a search value, favorites appear before non-favorites."""
        service = self._get_service()
        currency_uris = [self.currencyA.uri]
        # Mark user_2 (Tintin) as a favorite of user_1
        self.partner_2.write({"favorite_user_ids": [(4, self.user_1.id)]})

        domain = service._build_search_recipients_domain(
            currency_uris=currency_uris,
            value="herge",
        )
        recipients = service._build_recipients_set(
            currency_uris=currency_uris,
            domain=domain,
            value="herge",
            order="partner_public_name asc",
        )
        # Both partners match "herge" (email domain)
        fav_partners = [r.partner_id for r in recipients]
        self.assertEqual(len(fav_partners), 2)
        # The favorite (Tintin) must come first
        self.assertEqual(fav_partners[0], self.partner_2)
        self.assertEqual(fav_partners[1], self.partner_3)

    # ── Tests for _search_recipients_common (orchestration) ─────

    def test_search_recipients_common_with_empty_value(self):
        """_search_recipients_common without value should return favorites."""
        service = self._get_service()
        currency_A_backend_key = f"{self.currencyA.engine}:{self.currencyA.ident}"
        self.partner_2.write({"favorite_user_ids": [(4, self.user_1.id)]})

        result = service._search_recipients_common(
            backend_keys=[currency_A_backend_key],
            value="",
            offset=0,
            limit=30,
            order="name asc",
        )
        self.assertEqual(result.get("count", False), 1)
        row = result["rows"][0]
        self.assertEqual(row.get("name"), "Tintin")

    def test_search_recipients_common_with_value(self):
        """_search_recipients_common with a value should find matching partners."""
        service = self._get_service()
        currency_A_backend_key = f"{self.currencyA.engine}:{self.currencyA.ident}"

        result = service._search_recipients_common(
            backend_keys=[currency_A_backend_key],
            value="haddock",
            offset=0,
            limit=30,
            order="name asc",
        )
        self.assertEqual(result.get("count", False), 1)
        row = result["rows"][0]
        self.assertEqual(row.get("name"), "Capitaine Haddock")

    # ── Tests for sender wallet resolution ──────────────────────

    def _search_herge(self, sender_wallet_ident=None):
        """Search "herge" in currency A as user_1, returning partner names."""
        service = self._get_service()
        result = service.search_recipients(
            recipients_search_info=PartnerSearchInfo(
                value="herge",
                backend_keys=[f"{self.currencyA.engine}:{self.currencyA.ident}"],
                offset=0,
                limit=30,
                order="name asc",
                sender_wallet_ident=sender_wallet_ident,
            )
        )
        return [row["name"] for row in result["rows"]]

    def _create_wallet_A_1_pro(self, status="active"):
        return self.ResWallet.create(
            {
                "partner_id": self.partner_1.id,
                "name": "foo:a1pro",
                "ident": "a1pro",
                "alt_currency_id": self.currencyA.id,
                "status": status,
            }
        )

    def _restrict_sender_to_haddock(self, sender_wallet):
        self.env["wallet.restriction.rule"].create(
            {
                "name": "Restrict sender to Haddock",
                "sender_wallet_domain": f"[('id', '=', {sender_wallet.id})]",
                "recipient_wallet_domain": f"[('id', '=', {self.wallet_A_3.id})]",
            }
        )

    def test_search_without_sender_wallet_uses_the_single_wallet(self):
        self._restrict_sender_to_haddock(self.wallet_A_1)

        self.assertEqual(self._search_herge(), ["Capitaine Haddock"])

    def test_search_without_sender_wallet_ignores_pending_wallet(self):
        self._create_wallet_A_1_pro(status="to_confirm")
        self._restrict_sender_to_haddock(self.wallet_A_1)

        self.assertEqual(self._search_herge(), ["Capitaine Haddock"])

    def test_search_without_sender_wallet_fails_with_two_active_wallets(self):
        """Missing selection is a bad request (HTTP 400), never a 404."""
        self._create_wallet_A_1_pro()

        with self.assertRaises(UserError) as error:
            self._search_herge()
        # MissingError and AccessDenied are UserError subclasses
        self.assertIs(type(error.exception), UserError)

    def test_search_disambiguates_wallet_name_with_currency(self):
        """A name shared by wallets in two currencies resolves in the searched one."""
        self.ResWallet.create(
            {
                "partner_id": self.partner_1.id,
                "name": self.wallet_A_1.name,
                "ident": self.wallet_A_1.ident,
                "alt_currency_id": self.currencyB.id,
                "status": "active",
            }
        )
        self._restrict_sender_to_haddock(self.wallet_A_1)

        self.assertEqual(
            self._search_herge(self.wallet_A_1.name), ["Capitaine Haddock"]
        )

    def test_search_applies_the_named_sender_wallet_rule(self):
        wallet_A_1_pro = self._create_wallet_A_1_pro()
        self._restrict_sender_to_haddock(self.wallet_A_1)

        self.assertEqual(
            self._search_herge(self.wallet_A_1.name), ["Capitaine Haddock"]
        )
        self.assertEqual(
            self._search_herge(wallet_A_1_pro.name),
            ["Capitaine Haddock", "Tintin"],
        )

    def test_search_accepts_sender_wallet_uri(self):
        self._create_wallet_A_1_pro()
        self._restrict_sender_to_haddock(self.wallet_A_1)

        self.assertEqual(
            self._search_herge(self.wallet_A_1.uri), ["Capitaine Haddock"]
        )

    def test_search_refuses_unknown_sender_wallet(self):
        self._restrict_sender_to_haddock(self.wallet_A_1)

        with self.assertRaises(AccessDenied):
            self._search_herge("foo:unknown")

    def test_search_refuses_sender_wallet_of_another_user(self):
        with self.assertRaises(AccessDenied):
            self._search_herge(self.wallet_A_2.name)

    def test_search_refuses_sender_wallet_of_another_currency(self):
        with self.assertRaises(AccessDenied):
            self._search_herge(self.wallet_B_1.name)

    # ── Tests for grouping the matched wallets by partner ───────

    def _search_tintin(self, value="tintin"):
        """Search "tintin" in currency A as user_1, returning the rows."""
        service = self._get_service()
        return service.search_recipients(
            recipients_search_info=PartnerSearchInfo(
                value=value,
                backend_keys=[f"{self.currencyA.engine}:{self.currencyA.ident}"],
                offset=0,
                limit=30,
                order="name asc",
            )
        )

    def _create_wallet_A_2_pro(self, **vals):
        return self.ResWallet.create(
            {
                "partner_id": self.partner_2.id,
                "name": "foo:a2pro",
                "ident": "a2pro",
                "alt_currency_id": self.currencyA.id,
                "status": "active",
                **vals,
            }
        )

    def test_search_lists_a_partner_once_with_its_matched_wallets(self):
        self._create_wallet_A_2_pro()

        result = self._search_tintin()

        self.assertEqual(result["count"], 1)
        self.assertCountEqual(
            result["rows"][0]["monujo_backends"]["foo:currencyA"],
            [self.wallet_A_2.ident, "a2pro"],
        )

    def test_search_does_not_list_a_wallet_hidden_from_search(self):
        self._create_wallet_A_2_pro(hide_in_search_results=True)

        result = self._search_tintin()

        self.assertEqual(result["count"], 1)
        self.assertEqual(
            result["rows"][0]["monujo_backends"]["foo:currencyA"],
            [self.wallet_A_2.ident],
        )

    def test_search_does_not_list_a_wallet_excluded_by_the_payer_rule(self):
        wallet_A_2_pro = self._create_wallet_A_2_pro()
        self.env["wallet.restriction.rule"].create(
            {
                "name": "Restrict sender to the pro wallet",
                "sender_wallet_domain": f"[('id', '=', {self.wallet_A_1.id})]",
                "recipient_wallet_domain": f"[('id', '=', {wallet_A_2_pro.id})]",
            }
        )

        result = self._search_tintin()

        self.assertEqual(result["count"], 1)
        self.assertEqual(
            result["rows"][0]["monujo_backends"]["foo:currencyA"], ["a2pro"]
        )

    def test_search_returns_public_labels_for_each_matched_wallet(self):
        self.wallet_A_2.label = "Personal"
        self._create_wallet_A_2_pro(label="Shop")
        self.wallet_B_2.label = "Other currency"

        result = self._search_tintin()

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["rows"][0]["wallet_labels"], {
            "foo:currencyA": {self.wallet_A_2.ident: "Personal", "a2pro": "Shop"},
        })

    def test_search_by_public_label_returns_only_the_matching_wallet(self):
        self.wallet_A_2.label = "Personal"
        self._create_wallet_A_2_pro(label="Bookshop")

        result = self._search_tintin("BOOKSHOP")

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["rows"][0]["monujo_backends"]["foo:currencyA"], ["a2pro"])
        self.assertEqual(result["rows"][0]["wallet_labels"], {
            "foo:currencyA": {"a2pro": "Bookshop"},
        })

    def test_labels_do_not_expose_hidden_inactive_or_archived_wallets(self):
        wallet = self._create_wallet_A_2_pro(label="Bookshop")
        for values in [
            {"hide_in_search_results": True},
            {"status": "to_confirm"},
            {"active": False},
        ]:
            with self.subTest(values=values):
                wallet.write({"active": True, "status": "active", "hide_in_search_results": False})
                wallet.write(values)
                self.assertEqual(self._search_tintin("Bookshop")["rows"], [])
                self.assertEqual(self._search_tintin()["rows"][0]["wallet_labels"], {})

    def test_labels_respect_the_paying_wallet_restriction(self):
        self.wallet_A_2.label = "Personal"
        wallet = self._create_wallet_A_2_pro(label="Bookshop")
        self.env["wallet.restriction.rule"].create({
            "name": "Only the pro wallet",
            "sender_wallet_domain": f"[('id', '=', {self.wallet_A_1.id})]",
            "recipient_wallet_domain": f"[('id', '=', {wallet.id})]",
        })

        self.assertEqual(self._search_tintin("Personal")["rows"], [])
        self.assertEqual(self._search_tintin()["rows"][0]["wallet_labels"], {
            "foo:currencyA": {"a2pro": "Bookshop"},
        })

    def test_qr_lookup_exposes_only_the_requested_wallet_label(self):
        self.wallet_A_2.label = "Personal"
        wallet = self._create_wallet_A_2_pro(label="Bookshop")
        self.wallet_B_2.label = "Other currency"
        service = self._get_service()
        request = SimpleNamespace(params={
            "data": {"rp": self.partner_2.id, "rpb": wallet.name},
            "backend_keys": ["foo:currencyA"],
        })
        with patch.object(partner_services, "request", request):
            result = service.search_recipient_by_uri()

        self.assertEqual(result["wallet_labels"], {
            "foo:currencyA": {"a2pro": "Bookshop"},
        })
