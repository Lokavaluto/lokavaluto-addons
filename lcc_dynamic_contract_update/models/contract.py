# Copyright 2026 Lokavaluto
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo import models


class ContractContract(models.Model):
    """Keep the partner back-reference consistent with contract archiving."""

    _inherit = "contract.contract"

    def write(self, vals):
        """Clear the partner link when a contract gets archived.

        ``res.partner.allocation_contract_id`` is a plain many2one (not computed from
        a flag living on this model), so it would silently keep pointing
        to a contract that just got archived. Clearing it explicitly keeps
        the two sides aligned.

        :param vals: values to write on the contract.
        :return: True on success.
        """
        result = super().write(vals)

        if vals.get("active") is False:
            # sudo(): the archiving user may not be allowed to write
            # partners. The update is limited to clearing the
            # allocation_contract_id back-reference.
            self.env["res.partner"].sudo().search(
                [("allocation_contract_id", "in", self.ids)]
            ).write({"allocation_contract_id": False})

        return result
