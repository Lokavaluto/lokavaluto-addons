# Copyright 2026 Élabore
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    """Generic mechanism to keep one "dynamic" contract per partner in sync
    with changes made on that partner.

    This module only provides the mechanism (the field, the write() hook,
    the generic sync loop) with an *empty* field mapping. Client-specific
    modules are expected to inherit this model and extend
    ``_get_dynamic_contract_fields_map`` (and, if needed,
    ``_get_dynamic_contract_field_value``) instead of overriding write()
    directly, so several modules can contribute without overwriting each
    other's mapping.
    """

    _inherit = "res.partner"

    contract_id = fields.Many2one(
        comodel_name="contract.contract",
        string="Dynamically Synced Contract",
        # Restrict the widget to contracts actually belonging to this
        # partner. This is a UI-level safety net only; the real guarantee
        # is the SQL constraint below (it also covers imports/RPC writes).
        domain="[('partner_id', '=', id)]",
        help="Contract that gets automatically updated whenever the "
        "fields listed in the sync mapping change on this partner.",
    )

    # ------------------------------------------------------------------
    # Extension points
    # ------------------------------------------------------------------
    def _get_dynamic_contract_fields_map(self):
        """Return the mapping of res.partner fields to contract.contract
        fields that must be kept in sync.

        Client-specific modules MUST call ``super()`` and extend the
        returned dict rather than replacing it entirely, so that several
        modules (a generic base module + one module per client) can
        contribute their own fields without clobbering each other.

        :return: dict {partner_field_name: contract_field_name}
        """
        self.ensure_one()
        return {}

    def _get_dynamic_contract_field_value(self, partner_field):
        """Return the value to write on the contract for a given
        res.partner field.

        Override this for a specific field when a plain value copy is not
        enough (e.g. a many2one that must be converted to a display name,
        or a value built from several partner fields).

        :param partner_field: name of the res.partner field being synced
        :return: the value to write on the mapped contract field
        """
        self.ensure_one()
        return self[partner_field]

    def _get_dynamic_contract_product_trigger_fields(self):
        """Partner fields whose change must re-evaluate the dynamic
        contract product and resync the recurring line accordingly.

        The default implementation reads the two comparison fields
        configured on res.company (see ``_get_dynamic_contract_product``),
        since the selection rule is generic across clients and only the
        configured field names vary.
        """
        self.ensure_one()
        company = self.company_id or self.env.company
        return {
            field.name
            for field in (
                company.dynamic_contract_comparison_field_1_id,
                company.dynamic_contract_comparison_field_2_id,
            )
            if field
        }

    def _get_dynamic_contract_product(self):
        """Generic selection rule: compare the two res.company-configured
        numeric fields on this partner. Product A is used when
        (field_1 - field_2) is negative, Product B otherwise.

        This rule itself is not meant to be overridden per client — only
        the two comparison fields, configured on res.company, are
        expected to vary.
        """
        self.ensure_one()
        company = self.company_id or self.env.company

        field_1 = company.dynamic_contract_comparison_field_1_id.name
        field_2 = company.dynamic_contract_comparison_field_2_id.name
        if not field_1 or not field_2:
            raise UserError(
                _(
                    "Dynamic contract comparison fields are not "
                    "configured for company %s."
                )
                % company.display_name
            )

        difference = (self[field_1] or 0) - (self[field_2] or 0)
        return (
            company.dynamic_contract_product_a_id
            if difference < 0
            else company.dynamic_contract_product_b_id
        )

    def _get_dynamic_contract_line_values(self, product):
        """Values used to create/update the recurring contract line for
        the dynamically selected product. Override to set quantity,
        price, recurring parameters, etc. — those are likely to vary per
        client."""
        self.ensure_one()
        return {
            "product_id": product.id,
            "name": product.display_name,
            "quantity": 1,
        }

    # ------------------------------------------------------------------
    # Sync mechanism
    # ------------------------------------------------------------------
    def write(self, vals):
        res = super().write(vals)

        # Re-evaluate everything per partner since both the field mapping
        # and the comparison fields may depend on the record itself (e.g.
        # company-dependent configuration).
        for partner in self:
            mapping = partner._get_dynamic_contract_fields_map()
            trigger_fields = partner._get_dynamic_contract_product_trigger_fields()

            if "contract_id" in vals:
                # A new contract was just linked: push the full mapping
                # and resync the product line so it starts fully in sync
                # instead of waiting for the next partner field change.
                fields_to_sync = mapping.keys()
                sync_line = True
            else:
                fields_to_sync = set(mapping) & set(vals)
                sync_line = bool(trigger_fields & set(vals))

            if fields_to_sync:
                partner._sync_dynamic_contract(fields_to_sync)
            if sync_line:
                partner._sync_dynamic_contract_line()

        return res

    def _sync_dynamic_contract(self, fields_to_sync):
        """Push the given partner fields onto the linked dynamic contract,
        if any."""
        for partner in self:
            if not partner.contract_id:
                continue

            mapping = partner._get_dynamic_contract_fields_map()
            contract_vals = {
                mapping[field]: partner._get_dynamic_contract_field_value(field)
                for field in fields_to_sync
                if field in mapping
            }
            if not contract_vals:
                continue

            # sudo(): the user editing res.partner is not necessarily
            # granted write access on contract.contract.
            partner.contract_id.sudo().write(contract_vals)

    def _sync_dynamic_contract_line(self):
        """Ensure the linked dynamic contract has a recurring line for
        whichever of the two candidate products currently applies,
        switching or creating the line as needed.

        Shared across every client: only the product/comparison-field
        configuration on res.company changes, not this logic.
        """
        for partner in self:
            contract = partner.contract_id
            if not contract:
                continue

            company = partner.company_id or partner.env.company
            candidate_products = (
                company.dynamic_contract_product_a_id
                | company.dynamic_contract_product_b_id
            )
            if not candidate_products:
                continue

            product = partner._get_dynamic_contract_product()
            line = contract.contract_line_ids.filtered(
                lambda l: l.product_id in candidate_products
            )[:1]

            if line:
                if line.product_id != product:
                    line.sudo().write(
                        partner._get_dynamic_contract_line_values(product)
                    )
            else:
                contract.sudo().write(
                    {
                        "contract_line_ids": [
                            (
                                0,
                                0,
                                partner._get_dynamic_contract_line_values(
                                    product
                                ),
                            )
                        ],
                    }
                )

    # ------------------------------------------------------------------
    # Consistency guards
    # ------------------------------------------------------------------
    @api.constrains("contract_id")
    def _check_contract_id_partner(self):
        for partner in self:
            if (
                partner.contract_id
                and partner.contract_id.partner_id != partner
            ):
                raise ValidationError(
                    _(
                        "Contract %(contract)s does not belong to partner "
                        "%(partner)s.",
                        contract=partner.contract_id.display_name,
                        partner=partner.display_name,
                    )
                )

    @api.constrains("contract_id")
    def _check_contract_id_active(self):
        for partner in self:
            if partner.contract_id and not partner.contract_id.active:
                raise ValidationError(
                    _(
                        "Contract %s is archived and cannot be used as a "
                        "dynamically synced contract."
                    )
                    % partner.contract_id.display_name
                )

    # ------------------------------------------------------------------
    # Startup checks
    # ------------------------------------------------------------------
    def _register_hook(self):
        """Log a warning at registry load time if a mapping references a
        field that does not exist, instead of failing silently on the
        first write(). This is a defensive check only: it does not raise,
        so a typo in one client module does not break module loading for
        everyone else.
        """
        res = super()._register_hook()

        contract_fields = self.env["contract.contract"]._fields
        partner_fields = self._fields
        # A virtual, unsaved record is enough here since the mapping is
        # expected to be a static dict; if a client module ever needs to
        # build the mapping from the record's own data, this check should
        # be adapted (or skipped) for that module.
        mapping = self.new({})._get_dynamic_contract_fields_map()

        for partner_field, contract_field in mapping.items():
            if partner_field not in partner_fields:
                _logger.warning(
                    "partner_contract_dynamic_sync: res.partner field "
                    "'%s' referenced in the dynamic contract mapping "
                    "does not exist.",
                    partner_field,
                )
            if contract_field not in contract_fields:
                _logger.warning(
                    "partner_contract_dynamic_sync: contract.contract "
                    "field '%s' referenced in the dynamic contract "
                    "mapping does not exist.",
                    contract_field,
                )

        return res