from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class CyclosGroup(models.Model):
    """A group of users of the Cyclos server of a currency.

    Cyclos identifies a group by its id, and by its internal name when it
    has one: Odoo sends the internal name, or the id of a group without
    one. Groups come from Cyclos (``Load groups from Cyclos`` on the
    currency, or the group Odoo reads on a member); a group whose id Odoo
    does not know yet gets it when the groups are loaded.
    """

    _name = "cyclos.group"
    _description = "Cyclos group"
    _order = "alt_currency_id, name, id"
    _rec_names_search = ["name", "internal_name"]

    alt_currency_id = fields.Many2one(
        "res.alt.currency",
        string="Currency",
        required=True,
        ondelete="cascade",
        index=True,
    )
    name = fields.Char(string="Label", required=True)
    internal_name = fields.Char(
        string="Internal name",
        help="Internal name of the group in Cyclos; Cyclos groups without "
        "one are designated by their id.",
    )
    cyclos_id = fields.Char(string="Cyclos id", readonly=True)

    _sql_constraints = [
        (
            "internal_name_unique",
            "unique(alt_currency_id, internal_name)",
            "A Cyclos group appears only once per currency.",
        ),
        (
            "cyclos_id_unique",
            "unique(alt_currency_id, cyclos_id)",
            "A Cyclos group appears only once per currency.",
        ),
    ]

    @api.constrains("internal_name", "cyclos_id")
    def _check_designated(self):
        for group in self:
            if not (group.internal_name or group.cyclos_id):
                raise ValidationError(
                    _("The Cyclos group %s has neither internal name nor id.")
                    % group.name
                )

    @api.constrains("alt_currency_id")
    def _check_currency_of_users(self):
        for group in self:
            lines = self.env["res.alt.currency.cyclos.user.field"].sudo().search(
                [("group_ids", "in", group.ids)]
            )
            rules = self.env["cyclos.group.rule"].sudo().with_context(active_test=False).search(
                [("cyclos_group_id", "=", group.id)]
            )
            if (lines.currency_id | rules.alt_currency_id) - group.alt_currency_id:
                raise ValidationError(
                    _("The Cyclos group %s is used by another currency.") % group.name
                )

    @api.ondelete(at_uninstall=False)
    def _unlink_unless_used_by_lines(self):
        """Deleting a group would silently make the lines naming only it
        apply to all groups."""
        lines = self.env["res.alt.currency.cyclos.user.field"].sudo().search(
            [("group_ids", "in", self.ids)]
        )
        if lines:
            raise ValidationError(
                _("Cyclos user fields name these groups: %s. Remove them from the lines first.")
                % ", ".join(lines.group_ids.filtered(lambda g: g in self).mapped("name"))
            )

    def name_get(self):
        return [
            (
                group.id,
                group.name
                if group.name == group.reference()
                else f"{group.name} ({group.reference()})",
            )
            for group in self
        ]

    def reference(self):
        """Return how Cyclos designates this group: its internal name, or
        its id when it has none."""
        self.ensure_one()
        return self.internal_name or self.cyclos_id
