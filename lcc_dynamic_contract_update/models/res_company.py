# Copyright 2026 Élabore
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

NUMERIC_FIELD_TYPES = ("integer", "float", "monetary")


class ResCompany(models.Model):
    """Shared configuration for the dynamic contract recurring line.

    The two candidate products and the two res.partner fields used to
    pick between them are configuration data, identical in nature for
    every client — only the actual values differ. The selection rule
    itself (product A if field_1 - field_2 is negative, product B
    otherwise) lives in res.partner and is not meant to vary per client.
    """

    _inherit = "res.company"

    dynamic_contract_product_a_id = fields.Many2one(
        comodel_name="product.product",
        string="Dynamic Contract Product A",
        help="Used on the recurring contract line when "
        "(Comparison Field 1 - Comparison Field 2) is negative.",
    )
    dynamic_contract_product_b_id = fields.Many2one(
        comodel_name="product.product",
        string="Dynamic Contract Product B",
        help="Used on the recurring contract line when "
        "(Comparison Field 1 - Comparison Field 2) is zero or positive.",
    )
    dynamic_contract_comparison_field_1_id = fields.Many2one(
        comodel_name="ir.model.fields",
        string="Comparison Field 1",
        domain=[
            ("model", "=", "res.partner"),
            ("ttype", "in", NUMERIC_FIELD_TYPES),
        ],
    )
    dynamic_contract_comparison_field_2_id = fields.Many2one(
        comodel_name="ir.model.fields",
        string="Comparison Field 2",
        domain=[
            ("model", "=", "res.partner"),
            ("ttype", "in", NUMERIC_FIELD_TYPES),
        ],
    )

    @api.constrains(
        "dynamic_contract_comparison_field_1_id",
        "dynamic_contract_comparison_field_2_id",
    )
    def _check_dynamic_contract_comparison_fields(self):
        # Defensive check behind the view domain: covers imports, RPC
        # writes, or any path that bypasses the widget.
        for company in self:
            for field in (
                company.dynamic_contract_comparison_field_1_id,
                company.dynamic_contract_comparison_field_2_id,
            ):
                if field and field.ttype not in NUMERIC_FIELD_TYPES:
                    raise ValidationError(
                        _(
                            "Field %(field)s cannot be used as a dynamic "
                            "contract comparison field: it must be "
                            "numeric (integer, float or monetary).",
                            field=field.name,
                        )
                    )