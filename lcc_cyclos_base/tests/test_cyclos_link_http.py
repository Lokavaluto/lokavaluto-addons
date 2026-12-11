import html
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlparse

from odoo.tests import tagged
from odoo.tests.common import TEST_CURSOR_COOKIE_NAME, HttpCase, Opener

from odoo.addons.mail.tests.common import MockEmail


@tagged("post_install", "-at_install")
class TestCyclosLinkHttp(HttpCase, MockEmail):
    """The link Odoo e-mails when a Cyclos login carries the e-mail of an
    Odoo account works only in the browser that tried to log in."""

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.env["res.alt.currency"].create(
            {
                "name": "Cyclos Test Currency",
                "ident": "cyclostest",
                "active": True,
                "engine": "cyclos",
                "currency_unit_product_id": product.id,
                "cyclos_server_url": "https://cyclos.example.test/api",
            }
        )
        self.provider = self.env["auth.oauth.provider"].create(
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
        self.user = self.env["res.users"].create(
            {
                "name": "Alice",
                "login": "alice@example.test",
                "email": "alice@example.test",
            }
        )
        ## What Cyclos says of the logged-in Cyclos user.
        claims = {
            "user_id": "cyclos-alice",
            "name": "Alice",
            "preferred_username": "alice",
            "email": "alice@example.test",
        }
        validate = patch.object(
            self.registry["res.users"],
            "_auth_oauth_validate",
            autospec=True,
            side_effect=lambda *args: dict(claims),
        )
        validate.start()
        self.addCleanup(validate.stop)
        gateway = self.mock_mail_gateway()
        gateway.__enter__()
        self.addCleanup(gateway.__exit__, None, None, None)

    def _browser(self):
        """A new browser, with an Odoo session."""
        browser = Opener(self.cr)
        browser.cookies[TEST_CURSOR_COOKIE_NAME] = self.canonical_tag
        browser.get(self.base_url() + "/web/login?db=" + self.env.cr.dbname)
        return browser

    def _get(self, browser, url):
        """Where Odoo sends ``browser`` after it opened ``url``."""
        if not urlparse(url).netloc:
            url = self.base_url() + url
        response = browser.get(url, allow_redirects=False)
        return urlparse(response.headers["Location"])

    def _login_state(self, browser):
        """OAuth state of the Cyclos button of the login page, as ``browser``
        gets it."""
        page = browser.get(self.base_url() + "/web/login").text
        match = re.search(
            r'href="https://cyclos\.example\.test/api/oidc/authorize\?([^"]+)"', page
        )
        self.assertTrue(match, "no Cyclos button on the login page")
        return parse_qs(html.unescape(match.group(1)))["state"][0]

    def _signin(self, browser, state=None):
        """Come back from a Cyclos login into Odoo, started from the login
        page of ``browser`` unless another ``state`` is given."""
        state = state or self._login_state(browser)
        return self._get(
            browser,
            "/auth_oauth/signin?" + urlencode({"access_token": "tok", "state": state}),
        )

    def _link_url(self):
        """URL of the confirmation link of the last e-mail sent."""
        match = re.search(
            r"https?://[^\"'\s<>]+/cyclos/link/[\w-]+", self._mails[-1]["body"]
        )
        self.assertTrue(match, "no confirmation link in the e-mail")
        return match.group(0)

    def _cyclos_wallets(self):
        return self.env["res.partner.backend"].search(
            [("partner_id", "=", self.user.partner_id.id), ("type", "=", "cyclos")]
        )

    def test_link_in_the_browser_that_logged_in(self):
        browser = self._browser()

        sent = self._signin(browser)
        self.assertEqual(sent.path, "/web/login")
        self.assertEqual(parse_qs(sent.query), {"cyclos_link": ["sent"]})
        login_page = browser.get(self.base_url() + "/web/login?" + sent.query)
        self.assertIn("confirmation link", login_page.text)

        done = self._get(browser, self._link_url())
        self.assertEqual(parse_qs(done.query), {"cyclos_link": ["done"]})

        self.assertNotEqual(self._signin(browser).path, "/web/login")
        self.user.invalidate_recordset()
        self.assertEqual(self.user.oauth_uid, "cyclos-alice")

    def test_link_in_another_browser(self):
        browser = self._browser()
        self._signin(browser)

        refused = self._get(self._browser(), self._link_url())

        self.assertEqual(parse_qs(refused.query), {"cyclos_link": ["other_browser"]})
        self.assertFalse(self._cyclos_wallets())
        ## Not used up: still valid in the browser that logged in.
        done = self._get(browser, self._link_url())
        self.assertEqual(parse_qs(done.query), {"cyclos_link": ["done"]})

    def test_callback_forged_into_another_browser(self):
        ## The attacker starts a login in their browser, then makes the
        ## victim's browser come back from Cyclos with it (login CSRF): the
        ## victim's click on the e-mail would otherwise bind the attacker.
        attacker_state = self._login_state(self._browser())

        refused = self._signin(self._browser(), attacker_state)

        self.assertEqual(parse_qs(refused.query), {"cyclos_link": ["unsolicited"]})
        self.assertFalse(self._mails)
