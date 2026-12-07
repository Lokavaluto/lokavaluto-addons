import logging

from odoo.addons.component.core import Component

_logger = logging.getLogger(__name__)


class WalletService(Component):
    _inherit = "wallet.service"

    def _update_wallet(self, wallet, vals):
        """Update not implemented for cyclos backends."""
        if wallet.type == "cyclos":
            raise NotImplementedError("update is not implemented for cyclos backends")
        super()._update_wallet(wallet, vals)

    def _archive_wallet(self, wallet):
        """Archive not implemented for cyclos backends.

        Archiving needs a Cyclos permission model, which does not exist
        yet, to decide who may archive which wallet.
        """
        if wallet.type == "cyclos":
            raise NotImplementedError("archive is not implemented for cyclos backends")
        super()._archive_wallet(wallet)
