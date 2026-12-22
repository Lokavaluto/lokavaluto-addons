import json

from odoo import _, http
from odoo.http import request

from odoo.addons.auth_oauth.controllers.main import OAuthController, OAuthLogin

from ..models import cyclos_link_request as link
from ..models.wallet import PASSWORD_SETUP_ROUTE


def _cyclos_link_login_page(outcome):
    """Send the browser to the login page, showing ``outcome``."""
    response = request.redirect(f"/web/login?{link.LOGIN_PAGE_PARAM}={outcome}", 303)
    response.autocorrect_location_header = False
    return response


def _cyclos_link_message(outcome):
    """Return the ``(qcontext key, text)`` of the login page showing the
    outcome of a Cyclos login confirmation, or ``None``."""
    return {
        link.SENT: (
            "message",
            _(
                "This Cyclos account carries the e-mail of an existing "
                "account: we e-mailed it a confirmation link. Open it in this "
                "browser within an hour, then sign in with Cyclos again."
            ),
        ),
        link.TOO_MANY: (
            "error",
            _(
                "Too many confirmation e-mails were sent for this account: "
                "use the last one, or try again in an hour."
            ),
        ),
        link.DONE: (
            "message",
            _("Your Cyclos account is now linked: sign in with Cyclos again."),
        ),
        link.OTHER_BROWSER: (
            "error",
            _(
                "Open the confirmation link in the browser in which you "
                "signed in with Cyclos."
            ),
        ),
        link.INVALID: (
            "error",
            _(
                "This confirmation link is invalid, used or expired: sign in "
                "with Cyclos again to receive a new one."
            ),
        ),
        link.CONFLICT: (
            "error",
            _(
                "This Cyclos account is already linked to another account: "
                "contact the managers of the currency."
            ),
        ),
        link.UNSOLICITED: (
            "error",
            _(
                "This Cyclos login was not started from this page: use the "
                "Cyclos button below."
            ),
        ),
    }.get(outcome)


class CyclosOAuthController(OAuthController):
    @http.route()
    def signin(self, **kw):
        """Send members who log in with Cyclos to their portal home, and
        logins waiting for an e-mail confirmation to the login page."""
        response = super().signin(**kw)
        outcome = request.session.pop(link.SESSION_SIGNIN_OUTCOME, None)
        if outcome:
            return _cyclos_link_login_page(outcome)
        if not request.session.uid:
            return response
        provider = (
            request.env["auth.oauth.provider"]
            .sudo()
            .browse(json.loads(kw["state"])["p"])
            .exists()
        )
        if not provider:
            return response
        response.location = provider._cyclos_landing_url(
            request.env.user, response.location
        )
        return response


class CyclosOAuthLogin(OAuthLogin):
    def get_state(self, provider):
        """Mark the OAuth logins started from this browser, so that a
        callback forged into it is told apart."""
        state = super().get_state(provider)
        state[link.STATE_NONCE] = (
            request.env["cyclos.link.request"].sudo()._cyclos_login_nonce()
        )
        return state

    @http.route()
    def web_login(self, *args, **kw):
        response = super().web_login(*args, **kw)
        message = _cyclos_link_message(request.params.get(link.LOGIN_PAGE_PARAM))
        if message and response.is_qweb:
            key, text = message
            response.qcontext[key] = text
        return response


class CyclosLinkConfirmation(http.Controller):
    @http.route(
        f"{link.LINK_ROUTE}/<string:token>",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        sitemap=False,
    )
    def cyclos_link_confirm(self, token, **kwargs):
        """Bind the Cyclos account of the link to its Odoo account, when
        followed in the browser that logged in with Cyclos."""
        outcome = (
            request.env["cyclos.link.request"]
            .sudo()
            ._cyclos_confirm(token, request.session.get(link.SESSION_BROWSER_KEY))
        )
        response = _cyclos_link_login_page(outcome)
        ## The address carries the token.
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


class CyclosPasswordSetup(http.Controller):
    @http.route(
        f"{PASSWORD_SETUP_ROUTE}/<string:token>",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        sitemap=False,
    )
    def cyclos_set_password(self, token, **kwargs):
        """Send the holder of the link to Cyclos, to choose their password."""
        wallet = request.env["res.partner.backend"].sudo()
        wallet = wallet._cyclos_wallet_by_setup_token(token)
        if not wallet:
            return request.not_found()
        response = request.redirect(
            wallet._cyclos_password_setup_redirect(), code=303, local=False
        )
        ## The address carries a Cyclos session of the holder.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
