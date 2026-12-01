# Copyright 2026 Élabore
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo import models


class ContractContract(models.Model):
    _inherit = "contract.contract"

    def write(self, vals):
        res = super().write(vals)

        # Because res.partner.contract_id is a plain many2one (not
        # computed from a flag living on this model), it can silently
        # keep pointing to a contract that just got archived. Clear it
        # explicitly so the two sides never drift apart.
        if vals.get("active") is False:
            self.env["res.partner"].search(
                [("contract_id", "in", self.ids)]
            ).write({"contract_id": False})

        return res