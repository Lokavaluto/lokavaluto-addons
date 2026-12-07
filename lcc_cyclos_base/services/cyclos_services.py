import logging
from werkzeug.exceptions import NotFound
from odoo.addons.base_rest import restapi
from odoo.addons.base_rest_datamodel.restapi import Datamodel
from odoo.addons.component.core import Component

from odoo.exceptions import AccessDenied

_logger = logging.getLogger(__name__)


class CyclosService(Component):
    _inherit = "base.rest.service"
    _name = "cyclos.service"
    _usage = "cyclos"
    _collection = "lokavaluto.private.services"
    _description = """
        Ping Services
        Access to the ping services is allowed to everyone
    """

    @restapi.method(
        [(["/credit"], "POST")],
        input_param=Datamodel("cyclos.credit.info"),
        output_param=Datamodel("cyclos.credit.response"),
    )
    def credit(self, params):
        """
        Credit user account with amount, and generate accounting entry
        """
        partner = self.env.user.partner_id
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        _logger.debug("PARTNER ?: %s(%s)" % (partner.name, partner.id))
        owner_id = params.owner_id
        amount = params.amount
        CyclosCreditResponse = self.env.datamodels["cyclos.credit.response"]
        cyclos_response = CyclosCreditResponse(partial=True)
        if owner_id and amount:
            # Retrieve the partner's wallet - Only one can match the filter
            wallet_ids = list(
                filter(
                    lambda x: x.cyclos_id == str(owner_id),
                    partner.get_wallets_by_currency_type("cyclos"),
                )
            )
            if len(wallet_ids) == 0:
                raise NotFound("Wallet %s not found in Odoo" % owner_id)
            if not wallet_ids[0].is_topup_allowed:
                raise AccessDenied(f"Topup is not allowed on this wallet {owner_id}.")
            data = {
                "wallet_id": wallet_ids[0].id,
                "amount": amount,
            }
            credit_request = self.env["credit.request"].sudo().create(data)
            cyclos_response.order_url = (
                base_url + credit_request.order_id.get_portal_url()
            )
        return cyclos_response

    @restapi.method(
        [(["/contact"], "POST")],
        input_param=Datamodel("cyclos.partners.info"),
    )
    def contact(self, params):
        """Resolve public names for active and archived cyclos wallets."""

        ## Portal users cannot read other members' partners: search as
        ## superuser, only the partner id and public name are returned.
        partner = self.env["res.partner"].sudo()
        partner_ids = partner.search(
            [("lcc_backend_ids.cyclos_id", "in", params.addresses)]
        )
        res = {}
        for partner in partner_ids:
            wallets = partner.get_wallets_by_currency_type("cyclos")
            for wallet in wallets:
                res[wallet.cyclos_id] = {
                    "partner_id": partner.id,
                    "public_name": partner.public_name,
                }
        # Historical transactions still need names after a wallet is archived.
        # Resolve only missing addresses so the active owner always wins.
        missing = set(params.addresses) - res.keys()
        res.update(
            self.env["res.partner.backend"]._get_archived_wallet_contacts(
                missing, "cyclos", "cyclos_id"
            )
        )
        return res
