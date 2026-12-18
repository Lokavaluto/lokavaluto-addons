from odoo.addons.lcc_lokavaluto_app_connection.models.wallet import ResWallet
from odoo import models, fields, api
from odoo.osv import expression
from odoo.tools.safe_eval import safe_eval


class WalletRestrictionRule(models.Model):
    """A wallet restriction rule defines if a sender wallet is restricted to some recipients' wallet."""

    _name = "wallet.restriction.rule"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _description = "Wallet Restriction Rule"
    _order = "sequence"

    name = fields.Char("Name", tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    sequence = fields.Integer(tracking=True)
    sender_wallet_domain = fields.Char("Sender Wallet Domain", tracking=True)
    recipient_wallet_domain = fields.Char("Recipient Wallet Domain", tracking=True)

    recipients_matched_by_rule = fields.Many2many(
        "res.wallet",
        string="Recipients Matched By The Rule",
        compute="_compute_recipients_matched_by_rule",
        store=False,
    )

    @api.depends("recipient_wallet_domain")
    def _compute_recipients_matched_by_rule(self):
        ## The administrator's domain may filter on the recipients' partners,
        ## which portal users cannot read: evaluate it as superuser.
        Wallet = self.env["res.wallet"].sudo()
        for rule in self:
            rule.recipients_matched_by_rule = Wallet.search(
                rule._get_recipient_domain()
            )

    def _get_recipient_domain(self):
        """Return the ``res.wallet`` domain of the recipients this rule allows.

        Used both to list recipients and to check a transaction, so that
        both always agree. An empty ``recipient_wallet_domain`` is not a
        valid domain and raises, as it always did.
        """
        self.ensure_one()
        return expression.normalize_domain(safe_eval(self.recipient_wallet_domain))

    def recipient_is_allowed_by_rule(self, recipient: ResWallet) -> bool:
        return recipient in self.recipients_matched_by_rule
