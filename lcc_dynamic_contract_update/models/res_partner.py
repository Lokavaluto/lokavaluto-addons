# Copyright 2026 Lokavaluto
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.float_utils import float_compare

# Price of one digital currency unit on the allocation contract line.
CURRENCY_UNIT_PRICE = 1.0
# Monetary comparison precision, matching the usual currency precision.
ALIGNMENT_DIGITS = 2
# Partner fields whose change must trigger a contract line alignment.
SYNC_TRIGGER_FIELDS = frozenset(
    {"allocation_contract_id", "allocation_amount", "contribution_amount"}
)


class ResPartner(models.Model):
    """Keep a partner's allocation contract lines aligned with amounts.

    The partner carries the allocation amount (digital currency units to
    credit to its wallet) and the contribution amount (what the member
    actually pays). The linked allocation contract must carry:

    - one line for the currency unit product, with a quantity equal to the
      allocation amount and a unit price of one;
    - when the contribution differs from the allocation, one adjustment
      line using the under-donation product (negative difference) or the
      over-donation product (positive difference).

    Consumer modules that compute the two amounts are expected to write
    them through ``res.partner.write()`` or to call
    ``_sync_allocation_contract()`` after writing them, so the contract
    lines follow the values.
    """

    _inherit = "res.partner"

    allocation_contract_id = fields.Many2one(
        comodel_name="contract.contract",
        string="Allocation Contract",
        domain="[('partner_id', '=', id)]",
        help="Contract whose recurring lines are kept aligned with the "
        "allocation and contribution amounts of this partner.",
    )
    allocation_amount = fields.Monetary(
        string="Allocation amount",
        currency_field="currency_id",
        help="Amount of digital currency units to credit to the partner's "
        "wallet through the allocation contract.",
    )
    contribution_amount = fields.Monetary(
        string="Contribution amount",
        currency_field="currency_id",
        help="Amount actually paid by the partner. When it differs from the "
        "allocation, an under-donation or over-donation line adjusts the "
        "allocation contract invoice total.",
    )

    # ------------------------------------------------------------------
    # Synchronisation entry points
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        """Create partners, then align any allocation contract passed in.

        :param vals_list: list of value dictionaries for the new partners.
        :return: the created partner recordset.
        """
        partners = super().create(vals_list)
        partners._sync_allocation_contract()
        return partners

    def write(self, vals):
        """Write partners, then align their allocation contract when needed.

        The alignment runs only when the contract link or one of the two
        amounts is written, so unrelated partner writes stay cheap.

        :param vals: values to write on the partners.
        :return: True on success.
        """
        result = super().write(vals)
        if SYNC_TRIGGER_FIELDS & set(vals):
            self._sync_allocation_contract()
        return result

    def _sync_allocation_contract(self):
        """Align the allocation contract of every partner in the recordset.

        Partners without an allocation contract are ignored. This method
        is the entry point for consumer modules that compute the amounts
        outside a regular ``write()``.

        :return: None
        :raises UserError: when the contract configuration cannot provide
            the products needed by the current amounts.
        """
        for partner in self:
            if partner.allocation_contract_id:
                partner._apply_allocation_contract_lines()

    # ------------------------------------------------------------------
    # Line alignment
    # ------------------------------------------------------------------
    def _apply_allocation_contract_lines(self):
        """Reconcile the recurring lines of the linked allocation contract.

        :return: None
        :raises UserError: when the currency unit product, the required
            donation product, or the contract wallet is missing.
        """
        self.ensure_one()
        contract = self.allocation_contract_id
        # Constraints are validated at flush time, after this method runs.
        # Check the link and the amounts here so a bad value never reaches
        # the contract before the constraint raises.
        self._check_allocation_contract(contract)
        self._check_amounts()
        currency = self._get_allocation_currency()
        unit_product = currency.currency_unit_product_id
        if not unit_product:
            raise UserError(
                _(
                    "Currency %(currency)s has no currency unit product "
                    "configured; it is required to build the allocation "
                    "contract lines.",
                    currency=currency.display_name,
                )
            )

        allocation = self._round_amount(self.allocation_amount)
        contribution = self._round_amount(self.contribution_amount)
        if allocation <= 0:
            if contribution:
                raise UserError(
                    _(
                        "Partner %(partner)s has a contribution amount "
                        "without an allocation amount; the allocation "
                        "contract cannot be aligned.",
                        partner=self.display_name,
                    )
                )
            self._remove_contract_lines(
                self._get_unit_lines(contract, unit_product)
                | self._get_adjustment_lines(contract, currency)
            )
            return

        difference = self._round_amount(contribution - allocation)
        unit_lines = self._get_unit_lines(contract, unit_product)
        adjustment_lines = self._get_adjustment_lines(contract, currency)
        if len(unit_lines) > 1:
            raise UserError(
                _(
                    "Contract %(contract)s has several lines for the "
                    "currency unit product %(product)s; the allocation "
                    "contract cannot be aligned.",
                    contract=contract.display_name,
                    product=unit_product.display_name,
                )
            )
        if len(adjustment_lines) > 1:
            raise UserError(
                _(
                    "Contract %(contract)s has several donation lines; "
                    "the allocation contract cannot be aligned.",
                    contract=contract.display_name,
                )
            )

        self._align_contract_line(
            contract,
            unit_lines,
            self._prepare_unit_line_values(unit_product),
        )
        if difference == 0:
            self._remove_contract_lines(adjustment_lines)
        else:
            adjustment_product = self._get_donation_product(
                currency, difference
            )
            self._align_contract_line(
                contract,
                adjustment_lines,
                self._prepare_donation_line_values(
                    adjustment_product, difference
                ),
            )

        self._align_credit_request_amount(contract, allocation)

    def _align_contract_line(self, contract, lines, values):
        """Create, update or leave a managed contract line in place.

        :param contract: the allocation contract to align.
        :param lines: zero or one existing line for the managed product.
        :param values: the values the line must carry.
        :return: None
        """
        self.ensure_one()
        if lines:
            if not self._line_matches(lines, values):
                # sudo(): see the audit note in _apply_allocation_contract_lines.
                lines.sudo().write(values)
            return
        contract.sudo().write({"contract_line_ids": [(0, 0, values)]})

    def _align_credit_request_amount(self, contract, allocation):
        """Make the generated credit request follow the allocation amount.

        The invoice total follows the contribution amount, while the
        wallet must be credited with the allocation amount. The contract
        therefore uses a specific credit request amount.

        :param contract: the allocation contract to align.
        :param allocation: the allocation amount to credit.
        :return: None
        """
        self.ensure_one()
        if contract.different_credit_request_amount and not float_compare(
            contract.credit_request_amount,
            allocation,
            precision_digits=ALIGNMENT_DIGITS,
        ):
            return
        # sudo(): this runs from res.partner.write(), which any internal
        # user allowed to edit a partner can reach. The contract is
        # constrained to belong to that partner and only the credit request
        # amount is written here. The bypass is required because editing a
        # partner does not imply write access on contract.contract.
        contract.sudo().write(
            {
                "different_credit_request_amount": True,
                "credit_request_amount": allocation,
            }
        )

    def _get_unit_lines(self, contract, product):
        """Return the current lines carrying the currency unit product.

        :param contract: the allocation contract to inspect.
        :param product: the currency unit product of the currency.
        :return: a ``contract.line`` recordset.
        """
        self.ensure_one()
        return self._get_managed_lines(contract).filtered(
            lambda line: line.product_id == product
        )

    def _get_adjustment_lines(self, contract, currency):
        """Return the current lines carrying a donation product.

        :param contract: the allocation contract to inspect.
        :param currency: the currency holding the donation products.
        :return: a ``contract.line`` recordset.
        """
        self.ensure_one()
        donation_products = (
            currency.under_donation_product_id
            | currency.over_donation_product_id
        )
        return self._get_managed_lines(contract).filtered(
            lambda line: line.product_id in donation_products
        )

    def _get_managed_lines(self, contract):
        """Return the active, non-structural recurring lines of a contract.

        :param contract: the allocation contract to inspect.
        :return: a ``contract.line`` recordset.
        """
        self.ensure_one()
        return contract.contract_line_ids.filtered(
            lambda line: not line.is_canceled and not line.display_type
        )

    def _get_allocation_currency(self):
        """Return the currency configured on the contract's wallet.

        :return: a ``res.alt.currency`` record.
        :raises UserError: when the contract has no wallet or currency.
        """
        self.ensure_one()
        contract = self.allocation_contract_id
        wallet = contract.wallet_id
        if not wallet:
            raise UserError(
                _(
                    "Allocation contract %(contract)s has no wallet "
                    "configured; the currency products cannot be "
                    "determined.",
                    contract=contract.display_name,
                )
            )
        currency = wallet.alt_currency_id
        if not currency:
            raise UserError(
                _(
                    "Wallet %(wallet)s of allocation contract "
                    "%(contract)s has no currency.",
                    wallet=wallet.display_name,
                    contract=contract.display_name,
                )
            )
        return currency

    def _get_donation_product(self, currency, difference):
        """Return the donation product matching the difference sign.

        :param currency: the currency holding the donation products.
        :param difference: contribution minus allocation.
        :return: the under-donation product when negative, otherwise the
            over-donation product.
        :raises UserError: when the required product is not configured.
        """
        self.ensure_one()
        if difference < 0:
            product = currency.under_donation_product_id
            product_label = _("under-donation")
        else:
            product = currency.over_donation_product_id
            product_label = _("over-donation")
        if not product:
            raise UserError(
                _(
                    "Currency %(currency)s has no %(label)s product "
                    "configured; it is required to align allocation "
                    "contract %(contract)s.",
                    currency=currency.display_name,
                    label=product_label,
                    contract=self.allocation_contract_id.display_name,
                )
            )
        return product

    def _prepare_unit_line_values(self, product):
        """Return the values of the currency unit line.

        :param product: the currency unit product.
        :return: a dictionary of ``contract.line`` values.
        """
        self.ensure_one()
        return {
            "product_id": product.id,
            "name": product.display_name,
            "quantity": self.allocation_amount,
            "uom_id": product.uom_id.id,
            "automatic_price": False,
            "specific_price": CURRENCY_UNIT_PRICE,
        }

    def _prepare_donation_line_values(self, product, difference):
        """Return the values of the donation adjustment line.

        :param product: the under-donation or over-donation product.
        :param difference: contribution minus allocation.
        :return: a dictionary of ``contract.line`` values.
        """
        self.ensure_one()
        return {
            "product_id": product.id,
            "name": product.display_name,
            "quantity": 1.0,
            "uom_id": product.uom_id.id,
            "automatic_price": False,
            "specific_price": difference,
        }

    def _line_matches(self, line, values):
        """Tell whether a contract line already carries the given values.

        :param line: a ``contract.line`` record.
        :param values: the expected values.
        :return: True when every value is already applied.
        """
        self.ensure_one()
        for field_name, value in values.items():
            current = line[field_name]
            if field_name.endswith("_id"):
                current = current.id
            if field_name in ("quantity", "specific_price"):
                if (
                    float_compare(
                        current, value, precision_digits=ALIGNMENT_DIGITS
                    )
                    != 0
                ):
                    return False
            elif current != value:
                return False
        return True

    def _remove_contract_lines(self, lines):
        """Cancel then delete the given contract lines.

        ``contract.line.unlink()`` refuses lines that are not canceled, so
        the lines are canceled first.

        :param lines: a ``contract.line`` recordset.
        :return: None
        """
        self.ensure_one()
        if not lines:
            return
        lines.sudo().write({"is_canceled": True})
        lines.sudo().unlink()

    def _round_amount(self, amount):
        """Round an amount to the partner's currency precision.

        :param amount: the amount to round.
        :return: the rounded amount.
        """
        self.ensure_one()
        currency = self.currency_id or self.env.company.currency_id
        return currency.round(amount)

    # ------------------------------------------------------------------
    # Consistency guards
    # ------------------------------------------------------------------
    def _check_allocation_contract(self, contract):
        """Reject a contract that cannot be used as an allocation contract.

        :param contract: the contract to check.
        :return: None
        :raises ValidationError: when the contract belongs to another
            partner or is archived.
        """
        self.ensure_one()
        if contract.partner_id != self:
            raise ValidationError(
                _(
                    "Contract %(contract)s does not belong to partner "
                    "%(partner)s.",
                    contract=contract.display_name,
                    partner=self.display_name,
                )
            )
        if not contract.active:
            raise ValidationError(
                _(
                    "Contract %s is archived and cannot be used as an "
                    "allocation contract."
                )
                % contract.display_name
            )

    def _check_amounts(self):
        """Reject negative allocation or contribution amounts.

        :return: None
        :raises ValidationError: when one of the amounts is negative.
        """
        self.ensure_one()
        if self.allocation_amount < 0:
            raise ValidationError(
                _(
                    "Partner %(partner)s: the allocation amount cannot "
                    "be negative.",
                    partner=self.display_name,
                )
            )
        if self.contribution_amount < 0:
            raise ValidationError(
                _(
                    "Partner %(partner)s: the contribution amount cannot "
                    "be negative.",
                    partner=self.display_name,
                )
            )

    @api.constrains("allocation_contract_id")
    def _check_allocation_contract_id(self):
        """Validate the allocation contract link for every partner.

        :return: None
        :raises ValidationError: when the link is invalid.
        """
        for partner in self:
            if partner.allocation_contract_id:
                partner._check_allocation_contract(partner.allocation_contract_id)

    @api.constrains("allocation_amount", "contribution_amount")
    def _check_amounts_non_negative(self):
        """Validate the allocation and contribution amounts.

        :return: None
        :raises ValidationError: when one of the amounts is negative.
        """
        for partner in self:
            partner._check_amounts()
