import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    """Inherits partner:
    - add comchain fields in the partner form
    - add functions"""

    _inherit = "res.partner"

    ## Inverses of the technical wallet partners of comchain currencies.
    ## They let ``ir.rule`` domains recognize a technical wallet partner
    ## (Safe Wallet, Odoo Wallet) without hard-coding partner ids;
    ## archived currencies are included, their wallets keep their keys.
    safe_wallet_alt_currency_ids = fields.One2many(
        "res.alt.currency",
        "safe_wallet_partner_id",
        string="Safe Wallet of currencies",
        context={"active_test": False},
    )
    odoo_wallet_alt_currency_ids = fields.One2many(
        "res.alt.currency",
        "odoo_wallet_partner_id",
        string="Odoo Wallet of currencies",
        context={"active_test": False},
    )

    def show_app_access_buttons(self):
        # For comchain the app access buttons on the portal are always displayed
        # as long as the comchain currency is defined,
        # as the user needs to connect to Monujo to create its wallet
        res = super().show_app_access_buttons()
        if self.env["res.alt.currency"].search(
            [("active", "=", True), ("engine", "=", "comchain")]
        ):
            res = True
        return res
