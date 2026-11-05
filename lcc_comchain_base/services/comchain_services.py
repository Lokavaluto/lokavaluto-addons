import json
import logging

from werkzeug.exceptions import NotFound

from odoo.exceptions import AccessDenied, ValidationError

from odoo.addons.base_rest import restapi
from odoo.addons.lcc_lokavaluto_app_connection.tools import (
    WALLET_ACCOUNTS_MANAGER,
    require_group,
)
from odoo.addons.base_rest_datamodel.restapi import Datamodel
from odoo.addons.component.core import Component

_logger = logging.getLogger(__name__)


class ComchainService(Component):
    _inherit = "base.rest.service"
    _name = "comchain.service"
    _usage = "comchain"
    _collection = "lokavaluto.private.services"
    _description = """
        Comchain Services
        Access to the Comchain services is allowed to everyone connected
    """

    @restapi.method(
        [(["/contact"], "POST")],
        input_param=Datamodel("comchain.partners.info"),
    )
    def contact(self, params):
        """Resolve public names for active and archived comchain wallets."""
        ## Portal users cannot read other members' partners: search as
        ## superuser, only the partner id and public name are returned.
        partner = self.env["res.partner"].sudo()
        partner_ids = partner.search(
            [("lcc_backend_ids.comchain_id", "in", params.addresses)]
        )
        res = {}
        for partner in partner_ids:
            wallets = partner.get_wallets_by_currency_type("comchain")
            for wallet in wallets:
                res[wallet.comchain_id] = {
                    "partner_id": partner.id,
                    "public_name": partner.public_name,
                }
        # Historical transactions still need names after a wallet is archived.
        # Resolve only missing addresses so the active owner always wins.
        missing = set(params.addresses) - res.keys()
        res.update(
            self.env["res.wallet"]._get_archived_wallet_contacts(
                missing, "comchain", "comchain_id"
            )
        )
        return res

    @restapi.method(
        [(["/register"], "POST")],
        input_param=Datamodel("comchain.register.info"),
        cors="*",
    )
    def register(self, params):
        """
        Add comchain account details on partner
        """
        partner = self.env.user.partner_id
        # Older clients and wallet imports may omit the name. When supplied,
        # it is required to be non-empty; the wallet model checks the rest.
        label_values = {}
        label = getattr(params, "label", None)
        if label is not None:
            label = self.env["res.wallet"]._normalize_label(label)
            if not label:
                raise ValidationError("[label-required] A wallet name is required.")
            label_values["label"] = label
        currency_name = ""
        # Find the alternative currency on which the wallet must be created
        if isinstance(params.wallet, str):
            wallet_dict = json.loads(params.wallet)
            currency_name = wallet_dict["server"]["name"]
        elif isinstance(params.wallet, dict):
            currency_name = params.wallet["server"]["name"]
        else:
            raise ValueError(
                "Invalid type of field wallet (%r received)" % type(params.wallet)
            )

        domain = [
            ("engine", "=", "comchain"),
            ("active", "=", True),
            ("ident", "=", currency_name),
        ]
        alt_currency = self.env["res.alt.currency"].search(domain)
        if len(alt_currency) > 1:
            raise NotImplementedError(
                "Several alternative currencies found. Please contact your administrator."
            )
        if len(alt_currency) == 0:
            _logger.error(
                "Register wallet failed: currency '%s' not found",
                currency_name,
            )
            return {
                "error": "Currency '%s' not found." % currency_name,
                "status": "Error",
            }

        # Search for existing wallets (including archived) with this address
        Wallet = self.env["res.wallet"]
        wallets = Wallet.with_context(active_test=False).search(
            [
                ("alt_currency_id", "=", alt_currency.id),
                ("comchain_id", "=", params.address),
            ]
        )

        # Refuse if an active wallet with this address exists for another user
        active_foreign = wallets.filtered(
            lambda w: w.active and w.partner_id.id != partner.id
        )
        if active_foreign:
            return {
                "error": "Wallet is already registered to another user.",
                "status": "Error",
            }

        # Refuse if already active for this user
        active_own = wallets.filtered(
            lambda w: w.active and w.partner_id.id == partner.id
        )
        if active_own:
            return {
                "error": "Wallet already registered.",
                "status": "Error",
            }

        # Reactivate archived wallet for this user if it exists
        archived_own = wallets.filtered(
            lambda w: not w.active and w.partner_id.id == partner.id
        )
        if archived_own:
            # Without a new name, drop an old one now used by another wallet.
            if not label_values and archived_own[0]._find_label_clash(
                archived_own[0].label
            ):
                label_values["label"] = False
            archived_own[0].sudo().write(
                {
                    "active": True,
                    "comchain_status": "pending",
                    "comchain_wallet": params.wallet,
                    "comchain_message_key": params.message_key,
                    **label_values,
                }
            )
            return True

        # No existing wallet for this user — create a new one
        Wallet.sudo().create(
            {
                "name": "comchain:%s" % params.address,
                "alt_currency_id": alt_currency.id,
                "ident": params.address,
                "partner_id": partner.id,
                "comchain_status": "pending",
                "comchain_id": params.address,
                "comchain_wallet": params.wallet,
                "comchain_message_key": params.message_key,
                **label_values,
            }
        )
        return True

    @restapi.method(
        [(["/activate"], "POST")],
        input_param=Datamodel("comchain.activate.list"),
    )
    def activate(self, params):
        """
        Activate comchain account on partners

        """
        require_group(self.env, WALLET_ACCOUNTS_MANAGER)
        wallet_obj = self.env["res.wallet"]
        for account in params.accounts:
            domain = [
                ("comchain_id", "=", account.address),
            ]
            if account.recipient_id:
                domain.append(("partner_id", "=", account.recipient_id))
            wallet_id = wallet_obj.search(domain, limit=2)
            if len(wallet_id) == 0:
                raise NotFound("Wallet %s not found in Odoo" % account.address)
            if len(wallet_id) > 1:
                raise NotImplementedError(
                    "Several wallets retrieved with same address. Please contact your administrator"
                )
            wallet_id.activate(account.type, account.credit_min, account.credit_max)
        return True

    @restapi.method(
        [(["/discard"], "POST")],
        input_param=Datamodel("comchain.discard.list"),
    )
    def discard(self, params):
        """Discard comchain accounts"""
        require_group(self.env, WALLET_ACCOUNTS_MANAGER)
        wallet_obj = self.env["res.wallet"]
        for account in params.accounts:
            wallet_id = wallet_obj.search(
                [
                    ("comchain_id", "=", account.address),
                    ("partner_id", "=", account.recipient_id),
                ],
                limit=2,
            )
            if len(wallet_id) == 0:
                raise NotFound("Wallet %s not found in Odoo" % account.address)
            if len(wallet_id) > 1:
                raise NotImplementedError(
                    "Several wallets retrieved with same address. Please contact your administrator"
                )
            wallet_id.write({"active": False})
        return True

    @restapi.method(
        [(["/credit"], "POST")],
        input_param=Datamodel("comchain.credit.info"),
        output_param=Datamodel("comchain.credit.response"),
    )
    def credit(self, params):
        """Credit user account with amount and generate accounting entry"""
        partner = self.env.user.partner_id
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        _logger.debug("PARTNER ?: %s(%s)" % (partner.name, partner.id))
        comchain_address = params.comchain_address
        amount = params.amount
        comchainCreditResponse = self.env.datamodels["comchain.credit.response"]
        comchain_response = comchainCreditResponse(partial=True)
        if comchain_address and amount:
            # Retrieve the partner's wallet - Only one is expected to match the filter
            wallet_ids = list(
                filter(
                    lambda x: x.comchain_id == comchain_address,
                    partner.get_wallets_by_currency_type("comchain"),
                )
            )
            if len(wallet_ids) == 0:
                raise NotFound("Wallet %s not found in Odoo" % comchain_address)
            if not wallet_ids[0].is_topup_allowed:
                raise AccessDenied(
                    f"Topup is not allowed on this wallet {comchain_address}."
                )
            data = {
                "wallet_id": wallet_ids[0].id,
                "amount": amount,
            }
            credit_request = self.env["credit.request"].sudo().create(data)
            comchain_response.order_url = (
                base_url + credit_request.order_id.get_portal_url()
            )
        return comchain_response
