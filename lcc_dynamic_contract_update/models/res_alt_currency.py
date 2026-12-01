# Copyright 2026 Lokavaluto
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo import fields, models


class AlternativeCurrency(models.Model):
    """Configure the products used to adjust an allocation contract line.

    The recurring line of an allocation contract carries the digital
    currency units to credit to the partner's wallet. When the
    contribution differs from the allocation, a second line adjusts the
    invoice total: an under-donation product when the allocation is
    higher, an over-donation product when the contribution is higher.
    Both products belong to the currency configuration, next to the
    existing currency unit and commission products.
    """

    _inherit = "res.alt.currency"

    under_donation_product_id = fields.Many2one(
        comodel_name="product.product",
        string="Under-donation Product",
        tracking=True,
        help="Product used on the allocation contract when the allocation "
        "is higher than the contribution. The line carries the negative "
        "difference between the contribution and the allocation.",
    )
    over_donation_product_id = fields.Many2one(
        comodel_name="product.product",
        string="Over-donation Product",
        tracking=True,
        help="Product used on the allocation contract when the contribution "
        "is higher than the allocation. The line carries the positive "
        "difference between the contribution and the allocation.",
    )
