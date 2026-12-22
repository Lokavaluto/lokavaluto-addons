import re
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.mail.tests.common import MockEmail
from odoo.exceptions import AccessDenied


class TestCyclosAuthOauth(TransactionComponentCase, MockEmail):
    """Cyclos OAuth login: reconciliation by Cyclos wallet or by e-mail
    confirmation, ``res.partner.backend`` creation, with fail-loud
    preconditions (RAF of lok/2631)."""

    def setUp(self):
        super().setUp()

        self.ResUsers = self.env["res.users"]
        self.ResPartner = self.env["res.partner"]
        self.ResPartnerBackend = self.env["res.partner.backend"]
        self.ResAltCurrency = self.env["res.alt.currency"]
        self.AuthProvider = self.env["auth.oauth.provider"]

        self.currency_unit_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()

        # A Cyclos currency on a known server domain.
        self.cyclos_currency = self.ResAltCurrency.create(
            {
                "name": "Cyclos Test Currency",
                "ident": "cyclostest",
                "active": True,
                "engine": "cyclos",
                "currency_unit_product_id": self.currency_unit_product.id,
                "cyclos_server_url": "https://cyclos.example.test/api",
            }
        )

        # The matching OAuth provider (Cyclos OIDC endpoints).
        self.provider = self.AuthProvider.create(
            {
                "name": "cyclos",
                "client_id": "odoo",
                "scope": "openid profile email",
                "auth_endpoint": "https://cyclos.example.test/api/oidc/authorize",
                "validation_endpoint": "https://cyclos.example.test/api/oidc/token",
                "data_endpoint": "https://cyclos.example.test/api/oidc/userinfo",
                "body": "Se connecter avec Cyclos",
                "enabled": True,
            }
        )

        # A non-Cyclos provider (no /api/oidc/ in its endpoints).
        self.other_provider = self.AuthProvider.create(
            {
                "name": "other",
                "client_id": "other",
                "scope": "openid",
                "auth_endpoint": "https://accounts.example.org/o/oauth2/auth",
                "validation_endpoint": "https://accounts.example.org/token",
                "body": "Other",
                "enabled": True,
            }
        )

        self.cyclos_uid = "test-cyclos-uid-0001"
        self.oauth_data = {
            "user_id": self.cyclos_uid,
            "name": "Alice Cyclos",
            "email": "alice@example.test",
            "preferred_username": "alice",
        }
        self.params = {"access_token": "tok-abc", "state": "{}"}

    # --- provider detection -------------------------------------------------

    def test_is_cyclos_by_oidc_path(self):
        # Detected by the /api/oidc/ endpoint convention, not by currency
        # presence.
        self.assertTrue(self.provider._is_cyclos())
        self.assertFalse(self.other_provider._is_cyclos())

    def test_is_cyclos_stable_under_host_drift(self):
        # Even if endpoints point to a different host (IP drift), as long
        # as the /api/oidc/ path is present it is still detected as Cyclos.
        drifted = self.AuthProvider.create(
            {
                "name": "cyclos-drift",
                "client_id": "odoo",
                "scope": "openid profile email",
                "auth_endpoint": "http://10.0.0.99:8080/api/oidc/authorize",
                "validation_endpoint": "http://10.0.0.99:8080/api/oidc/token",
                "data_endpoint": "http://10.0.0.99:8080/api/oidc/userinfo",
                "body": "x",
                "enabled": True,
            }
        )
        self.assertTrue(drifted._is_cyclos())

    def test_signin_requires_preferred_username(self):
        # Cyclos endpoints but userinfo lacks preferred_username -> the
        # login is NOT treated as Cyclos: it defers to the base signin
        # (which must not raise our Cyclos-specific AccessDenied).
        oauth_data = {"user_id": "x", "email": "x@example.test"}
        try:
            self.ResUsers._auth_oauth_signin(
                self.provider.id, oauth_data, dict(self.params)
            )
        except AccessDenied as e:
            self.assertNotIn("Cyclos", str(e))
        except Exception:
            pass

    def test_alt_currency_for_provider(self):
        currency = self.provider._cyclos_alt_currency()
        self.assertEqual(currency, self.cyclos_currency)

    def test_alt_currency_empty_on_domain_mismatch(self):
        # Provider on a host that no currency advertises -> empty recordset.
        drifted = self.AuthProvider.create(
            {
                "name": "cyclos-drift",
                "client_id": "odoo",
                "scope": "openid profile email",
                "auth_endpoint": "http://10.0.0.99:8080/api/oidc/authorize",
                "validation_endpoint": "http://10.0.0.99:8080/api/oidc/token",
                "data_endpoint": "http://10.0.0.99:8080/api/oidc/userinfo",
                "body": "x",
                "enabled": True,
            }
        )
        currency = drifted._cyclos_alt_currency()
        self.assertFalse(currency)

    # --- signin: non-Cyclos provider untouched ------------------------------

    def test_non_cyclos_provider_defers_to_base(self):
        # A non-Cyclos provider must not trigger any Cyclos logic; here we
        # simply assert it does not raise our Cyclos-specific AccessDenied
        # about missing currency (it goes through the base path, which will
        # fail later for unrelated reasons -- not our concern).
        oauth_data = {"user_id": "x", "email": "x@example.org"}
        try:
            self.ResUsers._auth_oauth_signin(
                self.other_provider.id, oauth_data, dict(self.params)
            )
        except AccessDenied as e:
            self.assertNotIn("Cyclos", str(e))
        except Exception:
            pass

    # --- signin: fail-loud preconditions ------------------------------------

    def test_cyclos_provider_without_currency_raises(self):
        drifted = self.AuthProvider.create(
            {
                "name": "cyclos-drift",
                "client_id": "odoo",
                "scope": "openid profile email",
                "auth_endpoint": "http://10.0.0.99:8080/api/oidc/authorize",
                "validation_endpoint": "http://10.0.0.99:8080/api/oidc/token",
                "data_endpoint": "http://10.0.0.99:8080/api/oidc/userinfo",
                "body": "x",
                "enabled": True,
            }
        )
        with self.assertRaises(AccessDenied):
            self.ResUsers._auth_oauth_signin(
                drifted.id, dict(self.oauth_data), dict(self.params)
            )

    def test_cyclos_login_without_email_raises(self):
        oauth_data = {
            "user_id": self.cyclos_uid,
            "name": "No Email",
            "preferred_username": "noemail",
        }
        with self.assertRaises(AccessDenied):
            self.ResUsers._auth_oauth_signin(
                self.provider.id, oauth_data, dict(self.params)
            )

    def test_cyclos_login_with_empty_email_raises(self):
        oauth_data = dict(self.oauth_data)
        oauth_data["email"] = ""
        with self.assertRaises(AccessDenied):
            self.ResUsers._auth_oauth_signin(
                self.provider.id, oauth_data, dict(self.params)
            )

    # --- e-mail match: confirmation by e-mail ------------------------------
    #
    # Anybody may put any e-mail on their Cyclos profile: a Cyclos login
    # whose e-mail is that of an Odoo account (a user, or a contact without
    # user) links nothing and logs nobody in. Odoo e-mails that address a
    # link; followed in the browser that tried to log in, within the hour,
    # it binds the Cyclos account to the contact, and the next Cyclos
    # login enters the account.

    def _alice_user(self):
        return self.ResUsers.create(
            {
                "name": "Alice Existing",
                "login": "alice@example.test",
                "email": "alice@example.test",
            }
        )

    def _browser(self, key="browser-1"):
        """Act as the browser whose Odoo session holds ``key``."""
        return patch.object(
            type(self.env["cyclos.link.request"]),
            "_cyclos_browser_key",
            autospec=True,
            return_value=key,
        )

    def _link_requests(self, partner):
        return (
            self.env["cyclos.link.request"]
            .sudo()
            .search([("partner_id", "=", partner.id)])
        )

    def _cyclos_wallets(self, partner):
        return self.ResPartnerBackend.search(
            [("partner_id", "=", partner.id), ("type", "=", "cyclos")]
        )

    def _sent_link_token(self):
        """Token of the confirmation link of the only e-mail sent."""
        self.assertEqual(len(self._mails), 1)
        match = re.search(r"/cyclos/link/([\w-]+)", self._mails[0]["body"])
        self.assertTrue(match, "no confirmation link in the e-mail")
        return match.group(1)

    def _refused_signin(self, claims):
        """Log in with Cyclos, expecting a refusal, and keep what Odoo
        recorded: the login controller catches the refusal without
        rolling back, where ``assertRaises`` would."""
        try:
            self._signin(claims)
        except AccessDenied:
            return
        self.fail("The Cyclos login was not refused.")

    def _ask_confirmation(self, email="alice@example.test"):
        """Log in with Cyclos with ``email``, which Odoo knows: return the
        token of the link Odoo e-mails."""
        with self._browser(), self.mock_mail_gateway():
            self._refused_signin(self._claims(email=email))
            return self._sent_link_token()

    def _confirm(self, token, browser="browser-1"):
        return self.env["cyclos.link.request"].sudo()._cyclos_confirm(
            token, browser
        )

    def test_email_of_user_asks_confirmation(self):
        user = self._alice_user()

        with self._browser(), self.mock_mail_gateway():
            self._refused_signin(self._claims(email="alice@example.test"))
            self._sent_link_token()
            self.assertIn("alice@example.test", " ".join(self._mails[0]["email_to"]))

        user.invalidate_recordset()
        self.assertFalse(user.oauth_uid)
        self.assertFalse(self._cyclos_wallets(user.partner_id))
        self.assertEqual(
            self._link_requests(user.partner_id).cyclos_id, self.cyclos_uid
        )

    def test_email_of_contact_asks_confirmation(self):
        partner = self.ResPartner.create(
            {"name": "Norbert NoUser", "email": "alice@example.test"}
        )

        self._ask_confirmation()

        self.assertFalse(partner.with_context(active_test=False).user_ids)
        self.assertEqual(self._link_requests(partner).cyclos_id, self.cyclos_uid)

    def test_confirmed_link_lets_the_cyclos_login_in(self):
        user = self._alice_user()
        token = self._ask_confirmation()

        self.assertEqual(self._confirm(token), "done")

        login = self._signin(self._claims(email="alice@example.test"))
        self.assertEqual(login, user.login)
        user.invalidate_recordset()
        self.assertEqual(user.oauth_uid, self.cyclos_uid)

    def test_confirmed_link_creates_the_user_on_the_contact(self):
        partner = self.ResPartner.create(
            {"name": "Norbert NoUser", "email": "alice@example.test"}
        )
        self._confirm(self._ask_confirmation())

        login = self._signin(self._claims(email="alice@example.test"))

        self.assertEqual(
            self.ResUsers.search([("login", "=", login)]).partner_id, partner
        )

    def test_expired_link_binds_nothing(self):
        user = self._alice_user()
        token = self._ask_confirmation()
        self._link_requests(user.partner_id).expiration = (
            fields.Datetime.now() - timedelta(seconds=1)
        )

        self.assertEqual(self._confirm(token), "invalid")
        self.assertFalse(self._cyclos_wallets(user.partner_id))

    def test_link_works_once(self):
        self._alice_user()
        token = self._ask_confirmation()
        self._confirm(token)

        self.assertEqual(self._confirm(token), "invalid")

    def test_link_refused_once_the_address_changed(self):
        user = self._alice_user()
        token = self._ask_confirmation()
        user.write(
            {"login": "alice-new@example.test", "email": "alice-new@example.test"}
        )

        self.assertEqual(self._confirm(token), "invalid")
        self.assertFalse(self._cyclos_wallets(user.partner_id))

    def test_at_most_three_emails_per_hour(self):
        self._alice_user()

        with self._browser(), self.mock_mail_gateway():
            for _attempt in range(4):
                self._refused_signin(self._claims(email="alice@example.test"))
            self.assertEqual(len(self._mails), 3)

    def _allow_free_signup(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "auth_signup.invitation_scope", "b2c"
        )
        ## ``website`` takes the scope from the website instead.
        if "website" in self.env:
            self.env["website"].search([]).auth_signup_uninvited = "b2c"

    def test_unknown_email_creates_a_user(self):
        self._allow_free_signup()

        login = self._signin(self._claims(email="newcomer@example.test"))

        user = self.ResUsers.search([("login", "=", login)])
        self.assertEqual(user.oauth_uid, self.cyclos_uid)

    def test_already_linked_user_is_reused(self):
        linked = self.ResUsers.create(
            {
                "name": "Bob Linked",
                "login": "bob@example.test",
                "email": "bob@example.test",
                "oauth_provider_id": self.provider.id,
                "oauth_uid": self.cyclos_uid,
            }
        )
        oauth_data = dict(self.oauth_data)
        oauth_data["email"] = "bob@example.test"

        login = self.ResUsers._auth_oauth_signin(
            self.provider.id, oauth_data, dict(self.params)
        )
        self.assertEqual(login, linked.login)
        self.assertEqual(
            self.ResUsers.search_count([("oauth_uid", "=", self.cyclos_uid)]),
            1,
        )
        # access token refreshed on the reused user.
        linked.invalidate_recordset()
        self.assertEqual(linked.oauth_access_token, "tok-abc")

    # --- contact found by e-mail --------------------------------------------

    def test_partner_for_email_partner_with_user_raises(self):
        # A main profile partner that already has a user is an
        # inconsistency at this point: the user should have been found by
        # the e-mail reconciliation step (its login/e-mail diverged from
        # the partner's e-mail) -> explicit error, no silent skip.
        user = self.ResUsers.create(
            {
                "name": "Paula",
                "login": "paula-login@example.test",
                "email": "paula-login@example.test",
            }
        )
        # partner e-mail diverged from the user's login/e-mail
        user.partner_id.email = "paula@example.test"
        with self.assertRaises(AccessDenied):
            self.ResUsers._cyclos_partner_for_email("paula@example.test")

    def test_partner_for_email_ignores_non_main_profiles(self):
        # Public/position profiles are projections of a main profile and
        # must not be candidates.
        main = self.ResPartner.create(
            {"name": "Quentin", "email": "quentin-main@example.test"}
        )
        self.ResPartner.create(
            {
                "name": "Quentin public",
                "email": "quentin@example.test",
                "type": "other",
                "contact_id": main.id,
                "partner_profile": self.env.ref(
                    "partner_profiles.partner_profile_public"
                ).id,
            }
        )
        self.assertFalse(
            self.ResUsers._cyclos_partner_for_email("quentin@example.test")
        )

    def test_partner_for_email_ambiguous_raises(self):
        # Two partners may share an e-mail across kinds (lcc_members only
        # forbids duplicates among main profiles of the same kind).
        self.ResPartner.create(
            {"name": "Twin person", "email": "twin@example.test"}
        )
        self.ResPartner.create(
            {
                "name": "Twin company",
                "email": "twin@example.test",
                "is_company": True,
            }
        )
        with self.assertRaises(AccessDenied):
            self.ResUsers._cyclos_partner_for_email("twin@example.test")

    # --- reconciliation by Cyclos wallet ------------------------------------
    #
    # The OIDC ``sub`` is the Cyclos user id, which Odoo already stores as
    # the wallet's ``cyclos_id``: the wallet identifies the member even when
    # Cyclos does not expose the e-mail (product profile field disabled).

    def _wallet(self, partner, cyclos_id=None, currency=None):
        cyclos_id = cyclos_id or self.cyclos_uid
        return self.ResPartnerBackend.create(
            {
                "partner_id": partner.id,
                "alt_currency_id": (currency or self.cyclos_currency).id,
                "cyclos_id": cyclos_id,
                "name": f"cyclos:{cyclos_id}",
                "cyclos_status": "active",
            }
        )

    def _claims(self, **changes):
        """Cyclos userinfo claims for ``self.cyclos_uid``, without e-mail
        unless given."""
        claims = {
            "user_id": self.cyclos_uid,
            "name": "Member",
            "preferred_username": "407114",
        }
        claims.update(changes)
        return claims

    def _signin(self, claims):
        return self.ResUsers._auth_oauth_signin(
            self.provider.id, claims, dict(self.params)
        )

    def test_wallet_partner_without_user_gets_user_without_email_claim(self):
        partner = self.ResPartner.create(
            {"name": "Wally", "email": "wally@example.test"}
        )
        self._wallet(partner)

        login = self._signin(self._claims())

        user = self.ResUsers.search([("login", "=", login)])
        self.assertEqual(user.partner_id, partner)
        self.assertEqual(login, "wally@example.test")
        self.assertEqual(user.oauth_uid, self.cyclos_uid)
        self.assertEqual(user.oauth_provider_id, self.provider)

    def test_wallet_partner_wins_over_email_partner(self):
        wallet_partner = self.ResPartner.create(
            {"name": "Owner", "email": "owner@example.test"}
        )
        self._wallet(wallet_partner)
        self.ResPartner.create(
            {"name": "Homonym", "email": "changed@example.test"}
        )

        login = self._signin(self._claims(email="changed@example.test"))

        user = self.ResUsers.search([("login", "=", login)])
        self.assertEqual(user.partner_id, wallet_partner)

    def test_wallet_partner_single_user_is_linked(self):
        user = self.ResUsers.create(
            {"name": "Una", "login": "una-login", "email": "una@example.test"}
        )
        self._wallet(user.partner_id)

        login = self._signin(self._claims())

        self.assertEqual(login, "una-login")
        user.invalidate_recordset()
        self.assertEqual(user.oauth_uid, self.cyclos_uid)
        self.assertEqual(user.oauth_provider_id, self.provider)

    def test_wallet_partner_user_linked_elsewhere_raises(self):
        user = self.ResUsers.create(
            {
                "name": "Vera",
                "login": "vera@example.test",
                "oauth_provider_id": self.provider.id,
                "oauth_uid": "another-cyclos-identity",
            }
        )
        self._wallet(user.partner_id)

        with self.assertRaisesRegex(AccessDenied, "owner of the Cyclos wallet"):
            self._signin(self._claims(email="vera@example.test"))

    def test_wallet_on_two_partners_raises(self):
        self._wallet(self.ResPartner.create({"name": "A", "email": "a@x.test"}))
        self._wallet(self.ResPartner.create({"name": "B", "email": "b@x.test"}))

        with self.assertRaisesRegex(AccessDenied, "owner of the Cyclos wallet"):
            self._signin(self._claims(email="a@x.test"))

    def test_duplicate_wallets_same_partner_ok(self):
        partner = self.ResPartner.create(
            {"name": "Twice", "email": "twice@example.test"}
        )
        self._wallet(partner)
        self._wallet(partner)

        login = self._signin(self._claims())

        self.assertEqual(
            self.ResUsers.search([("login", "=", login)]).partner_id, partner
        )

    def test_wallet_of_other_currency_ignored(self):
        other_currency = self.ResAltCurrency.create(
            {
                "name": "Other Cyclos",
                "ident": "othercyclos",
                "active": True,
                "engine": "cyclos",
                "currency_unit_product_id": self.currency_unit_product.id,
                "cyclos_server_url": "https://other-cyclos.example.test/api",
            }
        )
        foreign = self.ResPartner.create(
            {"name": "Foreign", "email": "foreign@example.test"}
        )
        self._wallet(foreign, currency=other_currency)
        alice = self.ResPartner.create(
            {"name": "Alice", "email": "alice@example.test"}
        )

        self._ask_confirmation()

        self.assertTrue(self._link_requests(alice))
        self.assertFalse(self._link_requests(foreign))

    def test_wallet_partner_email_user_conflict_raises(self):
        partner = self.ResPartner.create(
            {"name": "Owner", "email": "owner@example.test"}
        )
        self._wallet(partner)
        self.ResUsers.create(
            {"name": "Someone else", "login": "taken@example.test"}
        )

        with self.assertRaisesRegex(AccessDenied, "owner of the Cyclos wallet"):
            self._signin(self._claims(email="taken@example.test"))

    def test_wallet_partner_without_any_email_raises(self):
        self._wallet(self.ResPartner.create({"name": "Mute"}))

        with self.assertRaisesRegex(AccessDenied, "owner of the Cyclos wallet"):
            self._signin(self._claims())

    def test_wallet_partner_several_users_raises(self):
        partner = self.ResPartner.create(
            {"name": "Shared", "email": "shared@example.test"}
        )
        for login in ("shared-1", "shared-2"):
            self.ResUsers.create(
                {"name": "Shared", "login": login, "partner_id": partner.id}
            )
        self._wallet(partner)

        with self.assertRaisesRegex(AccessDenied, "owner of the Cyclos wallet"):
            self._signin(self._claims(email="shared@example.test"))

    # --- backend creation ---------------------------------------------------

    def test_ensure_backend_creates_when_absent(self):
        user = self.ResUsers.create(
            {
                "name": "Carol",
                "login": "carol@example.test",
                "email": "carol@example.test",
            }
        )
        backend = user._cyclos_ensure_wallet(
            self.cyclos_currency, self.cyclos_uid
        )
        self.assertEqual(backend.type, "cyclos")
        self.assertEqual(backend.cyclos_id, self.cyclos_uid)
        self.assertEqual(backend.alt_currency_id, self.cyclos_currency)
        self.assertEqual(backend.name, f"cyclos:{self.cyclos_uid}")

    def test_ensure_backend_idempotent(self):
        user = self.ResUsers.create(
            {
                "name": "Dan",
                "login": "dan@example.test",
                "email": "dan@example.test",
            }
        )
        b1 = user._cyclos_ensure_wallet(
            self.cyclos_currency, self.cyclos_uid
        )
        b2 = user._cyclos_ensure_wallet(
            self.cyclos_currency, self.cyclos_uid
        )
        self.assertEqual(b1, b2)
        self.assertEqual(
            self.ResPartnerBackend.search_count(
                [
                    ("partner_id", "=", user.partner_id.id),
                    ("type", "=", "cyclos"),
                    ("cyclos_id", "=", self.cyclos_uid),
                ]
            ),
            1,
        )

    def test_ensure_backend_coexists_with_other_wallets(self):
        # A partner may already own OTHER cyclos wallets (different cyclos_id);
        # that is NOT a conflict -- the new one is created alongside.
        user = self.ResUsers.create(
            {
                "name": "Gina",
                "login": "gina@example.test",
                "email": "gina@example.test",
            }
        )
        self.ResPartnerBackend.create(
            {
                "partner_id": user.partner_id.id,
                "alt_currency_id": self.cyclos_currency.id,
                "cyclos_id": "another-wallet-id",
                "name": "cyclos:another-wallet-id",
                "cyclos_status": "active",
            }
        )
        backend = user._cyclos_ensure_wallet(
            self.cyclos_currency, self.cyclos_uid
        )
        self.assertEqual(backend.cyclos_id, self.cyclos_uid)
        # both wallets coexist on the partner.
        self.assertEqual(
            self.ResPartnerBackend.search_count(
                [
                    ("partner_id", "=", user.partner_id.id),
                    ("type", "=", "cyclos"),
                ]
            ),
            2,
        )

    def test_ensure_backend_same_cyclos_id_other_partner_raises(self):
        # Same cyclos_id already attached to a DIFFERENT partner -> integrity
        # error -> raise.
        other_partner = self.ResPartner.create({"name": "Other Owner"})
        self.ResPartnerBackend.create(
            {
                "partner_id": other_partner.id,
                "alt_currency_id": self.cyclos_currency.id,
                "cyclos_id": self.cyclos_uid,
                "name": f"cyclos:{self.cyclos_uid}",
                "cyclos_status": "active",
            }
        )
        user = self.ResUsers.create(
            {
                "name": "Helen",
                "login": "helen@example.test",
                "email": "helen@example.test",
            }
        )
        with self.assertRaises(AccessDenied):
            user._cyclos_ensure_wallet(
                self.cyclos_currency, self.cyclos_uid
            )

    def test_ensure_backend_no_currency_raises(self):
        user = self.ResUsers.create(
            {
                "name": "Ian",
                "login": "ian@example.test",
                "email": "ian@example.test",
            }
        )
        with self.assertRaises(AccessDenied):
            user._cyclos_ensure_wallet(
                self.env["res.alt.currency"], self.cyclos_uid
            )
