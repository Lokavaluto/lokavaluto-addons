from odoo.exceptions import AccessDenied
from odoo.addons.component.core import Component
from odoo.addons.base_rest_datamodel.restapi import Datamodel

from . import features, lcc_api


class CreditRequestService(Component):
    _inherit = "lcc.api.service"
    _name = "credit.request.service"
    _usage = "credit-request"

    @lcc_api([(["/pending"], "GET")], require_actions="validate-credit-request")
    @features("credit-request/0")
    def pending(self):
        """List the paid top-ups waiting to be issued in the caller's currency."""
        issuer = self._get_caller_wallet()
        requests = self.env["credit.request"].sudo().search([
            ("alt_currency_id", "=", issuer.alt_currency_id.id),
            ("state", "=", "pending"),
        ], order="create_date desc")
        partner_service = self.work.component(usage="partner")
        return [partner_service._get_credit_request_data(cr) for cr in requests]

    @lcc_api(
        [(["/validate"], "POST")], require_actions="validate-credit-request",
        input_param=Datamodel("credit.request.validation"),
    )
    @features("credit-request/0")
    def validate(self, params):
        """Record that the caller wallet issued these top-ups.

        ``transaction_hash`` is the hash of the issuing transaction. An
        identical call can be repeated: see ``_validate_from_wallet``.
        """
        issuer = self._get_caller_wallet()
        requests = self.env["credit.request"].sudo().browse(params.ids).exists()
        if not params.ids or set(requests.ids) != set(params.ids):
            raise AccessDenied("Unknown credit request.")
        requests._validate_from_wallet(issuer, params.transaction_hash)
        return True

    @lcc_api([(["/in-error"], "GET")], require_actions="validate-credit-request")
    @features("credit-request/0")
    def in_error(self):
        """List the paid top-ups whose credit failed in the caller's currency.

        Each row also gives the reason of the failure.
        """
        issuer = self._get_caller_wallet()
        requests = self.env["credit.request"].sudo().search([
            ("alt_currency_id", "=", issuer.alt_currency_id.id),
            ("state", "=", "error"),
        ], order="create_date desc")
        partner_service = self.work.component(usage="partner")
        return [
            {
                **partner_service._get_credit_request_data(cr),
                "error_message": cr.error_message or "",
            }
            for cr in requests
        ]
