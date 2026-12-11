import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessDenied
from odoo.http import request

_logger = logging.getLogger(__name__)

## Odoo route of the link e-mailed to confirm a Cyclos login.
LINK_ROUTE = "/cyclos/link"
LINK_TOKEN_BYTES = 32
## Time the owner of the account has to follow the link.
LINK_LIFETIME = timedelta(hours=1)
## Confirmation e-mails sent at most to one contact within ``LINK_LIFETIME``.
LINK_REQUESTS_MAX = 3
## Time requests are kept after their expiration, for the record.
LINK_REQUESTS_KEPT = timedelta(days=30)

## Key of the Odoo session holding the secret of the browser, which the
## link must be followed in.
SESSION_BROWSER_KEY = "lcc_cyclos_link_browser_key"
## Key of the Odoo session holding the nonce that the OAuth state of the
## logins started from its login page carries (key ``STATE_NONCE``): a
## callback without it was not started in this browser (login CSRF).
SESSION_LOGIN_NONCE = "lcc_cyclos_link_login_nonce"
STATE_NONCE = "lcc_n"
## Key of the Odoo session holding the outcome of the Cyclos login that
## asked for a confirmation, for the login controller to show it.
SESSION_SIGNIN_OUTCOME = "lcc_cyclos_link_signin_outcome"
## Parameter of the login page naming the outcome to show.
LOGIN_PAGE_PARAM = "cyclos_link"

## Outcomes, shown on the login page.
SENT = "sent"
TOO_MANY = "too_many"
DONE = "done"
OTHER_BROWSER = "other_browser"
INVALID = "invalid"
CONFLICT = "conflict"
UNSOLICITED = "unsolicited"


def _digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


class CyclosLinkRequest(models.Model):
    """A Cyclos login carrying the e-mail of an Odoo account, waiting for
    the owner of that e-mail to confirm it.

    Anybody may put any e-mail on their Cyclos profile, so that e-mail
    proves nothing. Odoo e-mails a link to the address it holds; following
    it, in the browser that logged in with Cyclos, binds the Cyclos
    account to the contact: Odoo gives the contact the wallet of that
    Cyclos id, through which the next Cyclos login finds it.
    """

    _name = "cyclos.link.request"
    _description = "Cyclos login waiting for an e-mail confirmation"
    _order = "id desc"

    partner_id = fields.Many2one(
        "res.partner",
        string="Contact",
        required=True,
        index=True,
        ondelete="cascade",
        help="Contact whose e-mail the Cyclos account carries.",
    )
    alt_currency_id = fields.Many2one(
        "res.alt.currency", string="Currency", required=True, ondelete="cascade"
    )
    cyclos_id = fields.Char(string="Cyclos id", required=True)
    cyclos_login = fields.Char(string="Cyclos login")
    cyclos_name = fields.Char(string="Cyclos name")
    email = fields.Char(
        string="E-mail", required=True, help="Address the link was sent to."
    )
    token_hash = fields.Char(required=True, index=True)
    browser_key_hash = fields.Char(required=True)
    expiration = fields.Datetime(required=True)
    confirmation_date = fields.Datetime()

    @api.model
    def _cyclos_login_nonce(self):
        """Nonce of the browser of the current request, for the OAuth state
        of the logins it starts."""
        nonce = request.session.get(SESSION_LOGIN_NONCE)
        if not nonce:
            nonce = secrets.token_urlsafe(LINK_TOKEN_BYTES)
            request.session[SESSION_LOGIN_NONCE] = nonce
        return nonce

    @api.model
    def _cyclos_browser_key(self, params):
        """Secret of the browser of the current request, kept in its Odoo
        session, when that browser started the Cyclos login of the OAuth
        ``params``: else the callback was forged into it (login CSRF), and
        the login is refused."""
        if not request:
            raise AccessDenied(_("Confirming a Cyclos login needs a browser."))
        try:
            state = json.loads(params.get("state") or "{}")
        except ValueError:
            state = {}
        nonce = request.session.get(SESSION_LOGIN_NONCE)
        if not nonce or not hmac.compare_digest(
            str(state.get(STATE_NONCE) or ""), nonce
        ):
            self._cyclos_signin_outcome(UNSOLICITED)
            raise AccessDenied(
                _("Cyclos login not started from the login page of this browser.")
            )
        key = request.session.get(SESSION_BROWSER_KEY)
        if not key:
            key = secrets.token_urlsafe(LINK_TOKEN_BYTES)
            request.session[SESSION_BROWSER_KEY] = key
        return key

    @api.model
    def _cyclos_signin_outcome(self, outcome):
        if request:
            request.session[SESSION_SIGNIN_OUTCOME] = outcome

    @api.model
    def _cyclos_ask_confirmation(self, partner, alt_currency, claims, email, params):
        """E-mail ``email``, the address Odoo holds for ``partner``, a link
        binding the Cyclos account of ``claims`` to ``partner``, then refuse
        the login: it always raises ``AccessDenied``. ``params`` are those
        of the OAuth callback."""
        partner.ensure_one()
        browser_key = self._cyclos_browser_key(params)
        cyclos_id = claims["user_id"]
        recent = self.search_count(
            [
                ("partner_id", "=", partner.id),
                ("create_date", ">", fields.Datetime.now() - LINK_LIFETIME),
            ]
        )
        if recent >= LINK_REQUESTS_MAX:
            _logger.warning(
                "Cyclos login %s carries the e-mail of %s: %s confirmation "
                "e-mails already sent within %s, none sent.",
                cyclos_id,
                partner.display_name,
                recent,
                LINK_LIFETIME,
            )
            self._cyclos_signin_outcome(TOO_MANY)
            raise AccessDenied(
                _("Too many confirmation e-mails sent to %s.") % partner.display_name
            )

        token = secrets.token_urlsafe(LINK_TOKEN_BYTES)
        link = self.create(
            {
                "partner_id": partner.id,
                "alt_currency_id": alt_currency.id,
                "cyclos_id": cyclos_id,
                "cyclos_login": claims.get("preferred_username"),
                "cyclos_name": claims.get("name"),
                "email": email,
                "token_hash": _digest(token),
                "browser_key_hash": _digest(browser_key),
                "expiration": fields.Datetime.now() + LINK_LIFETIME,
            }
        )
        template = self.env.ref("lcc_cyclos_base.mail_template_cyclos_link")
        template.with_context(
            cyclos_link_url=f"{link.get_base_url()}{LINK_ROUTE}/{token}"
        ).send_mail(link.id, force_send=True)
        _logger.info(
            "Cyclos login %s carries the e-mail of %s: confirmation link "
            "e-mailed (request %s).",
            cyclos_id,
            partner.display_name,
            link.id,
        )
        self._cyclos_signin_outcome(SENT)
        raise AccessDenied(
            _(
                "Cyclos login %(cyclos)s carries the e-mail of %(partner)s: "
                "a confirmation link was e-mailed."
            )
            % {"cyclos": cyclos_id, "partner": partner.display_name}
        )

    @api.model
    def _cyclos_confirm(self, token, browser_key):
        """Bind the Cyclos account of the request carrying ``token`` to its
        contact, when ``browser_key`` is the secret of the browser that
        logged in. Return the outcome."""
        link = self.search(
            [
                ("token_hash", "=", _digest(token or "")),
                ("confirmation_date", "=", False),
                ("expiration", ">", fields.Datetime.now()),
            ],
            limit=1,
        )
        if not link:
            return INVALID
        ## A mail scanner or another browser opening the link uses nothing up.
        if not browser_key or not hmac.compare_digest(
            link.browser_key_hash, _digest(browser_key)
        ):
            return OTHER_BROWSER
        ## The address may have changed since: its former owner proves
        ## nothing any more.
        partner = link.partner_id
        users = partner.with_context(active_test=False).user_ids
        if link.email not in {
            partner.email,
            *users.mapped("login"),
            *users.mapped("email"),
        }:
            return INVALID
        try:
            link.partner_id._cyclos_ensure_wallet(link.alt_currency_id, link.cyclos_id)
        except AccessDenied as e:
            _logger.warning("Cyclos link request %s not confirmed: %s", link.id, e)
            return CONFLICT
        link.confirmation_date = fields.Datetime.now()
        _logger.info(
            "Cyclos account %s bound to %s by e-mail confirmation (request %s).",
            link.cyclos_id,
            link.partner_id.display_name,
            link.id,
        )
        return DONE

    @api.autovacuum
    def _gc_cyclos_link_requests(self):
        self.search(
            [("expiration", "<", fields.Datetime.now() - LINK_REQUESTS_KEPT)]
        ).unlink()
