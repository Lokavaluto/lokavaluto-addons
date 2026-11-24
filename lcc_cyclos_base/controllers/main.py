import json

from odoo import http
from odoo.http import request

from odoo.addons.auth_oauth.controllers.main import OAuthController

from ..models.wallet import PASSWORD_SETUP_ROUTE


class CyclosOAuthController(OAuthController):
    @http.route()
    def signin(self, **kw):
        """Send members who log in with Cyclos to their portal home."""
        response = super().signin(**kw)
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
