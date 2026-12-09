import logging
from datetime import datetime

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class AlternativeCurrency(models.Model):
    """An alternative currency is a currency managed by Odoo on a external financial backend.
    Each currency can have its own parameters and its wallets.
    """

    _name = "res.alt.currency"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _description = "Alternative Currency"

    name = fields.Char("Name", tracking=True)
    active = fields.Boolean(default=True, tracking=True)

    ident = fields.Char("Currency Ident", tracking=True)
    engine = fields.Selection(
        [("foo", "Value defined only for testing purposes")],
        string="Transaction Engine",
        required=True,
        tracking=True,
    )  # You can find real type values in lcc_comchain_base and lcc_cyclos_base,
    uri = fields.Char("Currency URI", compute="_compute_currency_uri", store=True, tracking=True)

    activate_automatic_topup = fields.Boolean(
        "Activate Automatic Topup",
        tracking=True,
        help="Credit a paid top-up at once, without the approval of an "
        "administrator. It can only be activated on a currency that has "
        "everything its transaction engine needs for it.",
    )
    automatic_topup_issue = fields.Char(
        "Automatic Topup Issue",
        compute="_compute_automatic_topup_issue",
        help="What prevents the automatic top-up from working on this currency.",
    )
    currency_unit_product_id = fields.Many2one(
        "product.product",
        string="Currency Unit Product",
        tracking=True,
    )
    commission_product_id = fields.Many2one(
        "product.product",
        string="Commission Product",
        tracking=True,
    )

    @api.depends("engine", "ident")
    def _compute_currency_uri(self):
        for cur in self:
            cur.uri = "%s://%s" % (cur.engine, cur.ident)

    @api.depends("engine")
    def _compute_automatic_topup_issue(self):
        for currency in self:
            issue = currency._get_automatic_topup_issue()
            currency.automatic_topup_issue = (
                issue and f"The automatic top-up cannot work: {issue}"
            )

    def _get_automatic_topup_issue(self):
        """Return what prevents the automatic top-up on this currency, or False.

        Each engine add-on tells what its own currencies need to credit a
        paid top-up by themselves.
        """
        self.ensure_one()
        return False

    @api.constrains("engine", "activate_automatic_topup")
    def _check_automatic_topup(self):
        """Refuse the automatic top-up on a currency that cannot perform it."""
        for currency in self:
            if not currency.activate_automatic_topup:
                continue
            issue = currency._get_automatic_topup_issue()
            if issue:
                msg = (
                    f"The automatic top-up cannot be activated on currency "
                    f"{currency.name}: {issue}"
                )
                raise ValidationError(msg)

    def _search_active_wallets(self, domain=None):
        """Search active wallets on this currency with optional extra domain.

        Always filters on ``alt_currency_id``, ``active=True``,
        and ``status='active'``.
        """
        self.ensure_one()
        base_domain = [
            ("alt_currency_id", "=", self.id),
            ("active", "=", True),
            ("status", "=", "active"),
        ]
        if domain:
            base_domain += domain
        return self.env["res.wallet"].search(base_domain)

    def _safe_wallet_partners(self):
        return []

    def _get_technical_wallet(self, partner, role):
        """Return the single wallet that ``partner`` holds in this currency.

        ``role`` names the wallet in error messages (e.g. "safe wallet").
        Raise ``UserError`` when no partner is configured, or when the partner
        has no wallet or several wallets in this currency. Archived wallets are
        ignored. On a currency being edited in a form, the wallets are those
        of the saved currency: a currency not saved yet has none.
        """
        self.ensure_one()
        if not partner:
            msg = f"No {role} partner is configured for currency {self.name}."
            raise UserError(msg)
        wallets = self.env["res.wallet"]
        if self._origin:
            wallets = wallets.search(
                [
                    ("partner_id", "=", partner.id),
                    ("alt_currency_id", "=", self._origin.id),
                ]
            )
        if not wallets:
            msg = (
                f"The {role} partner {partner.name} (id: {partner.id}) "
                f"has no wallet in currency {self.name}."
            )
            raise UserError(msg)
        if len(wallets) > 1:
            msg = (
                f"The {role} partner {partner.name} (id: {partner.id}) "
                f"has several wallets in currency {self.name}: "
                f"{', '.join(wallets.mapped('name'))}."
            )
            raise UserError(msg)
        if wallets.status != "active":
            _logger.warning(
                "The %s %s of currency %s is not active (status: %s).",
                role,
                wallets.name,
                self.name,
                wallets.status,
            )
        return wallets

    def _get_safe_wallet(self):
        """Return the wallet holding this currency's reserve.

        Each engine add-on overrides this for its own currencies.
        """
        self.ensure_one()
        msg = f"Currency {self.name} has no safe wallet for engine {self.engine}."
        raise UserError(msg)

    def _technical_wallet_partners(self):
        """Partners that may hold only one wallet in this currency.

        Each engine add-on adds the partners of its technical wallets.
        """
        self.ensure_one()
        return self.env["res.partner"]

    def _check_technical_wallet_partners(self, partners=None):
        """Refuse a technical partner holding several wallets in a currency.

        Only check ``partners`` when given, so that one wallet change is not
        refused because of another partner's existing configuration.
        """
        Wallet = self.env["res.wallet"]
        for currency in self:
            technical = currency._technical_wallet_partners()
            if partners is not None:
                technical &= partners
            for partner in technical:
                wallets = Wallet.search(
                    [
                        ("partner_id", "=", partner.id),
                        ("alt_currency_id", "=", currency.id),
                    ]
                )
                if len(wallets) > 1:
                    msg = (
                        f"Partner {partner.name} (id: {partner.id}) holds a "
                        f"technical wallet of currency {currency.name} and "
                        f"cannot have several wallets in it: "
                        f"{', '.join(wallets.mapped('name'))}."
                    )
                    raise ValidationError(msg)

    def get_currency_json_data(self):
        """Return normalized currency's data"""
        self.ensure_one()
        return {
            "type": "%s:%s" % (self.engine, self.ident),
            "accounts": [],
            "min_credit_amount": getattr(
                self.sudo().currency_unit_product_id, "sale_min_qty", 0
            ),
            "max_credit_amount": getattr(
                self.sudo().currency_unit_product_id, "sale_max_qty", 0
            ),
        }

    def _cron_import_new_digital_currency_debit_requests(
        self, currency_uri=None, start=None, end=None
    ) -> None:
        if (start is not None or end is not None) and currency_uri is None:
            raise ValueError(
                "When start or end is set, currency_uri must be set too.",
            )
        if currency_uri is None:
            currencies = self.search([("active", "=", True)])
        else:
            if not isinstance(currency_uri, str):
                raise ValueError("currency_uri must be a string.")
            currencies = self.search([("uri", "=", currency_uri)])
            if len(currencies) == 0:
                raise ValueError(
                    f"No currency found for uri {currency_uri}.",
                )

        for alt_currency in currencies:
            _logger.info(
                f"Start sync debit request for alt currency {alt_currency.name}.",
            )
            alt_currency._sync_new_debit_requests(start, end)
            _logger.info(
                f"Sync of debit request for alt currency {alt_currency.name} finished.",
            )

    def _assert_transaction_valid(self, transaction) -> None:
        """Check if the transaction has all required fields."""
        for field in [
            "sender",
            "amount",
            "backend_ident",
            "transaction_id",
            "transaction_date",
        ]:
            if not transaction.get(field):
                msg = f"Transaction has no {field}"
                raise ValueError(msg)

    def _sync_new_debit_requests(self, start=None, end=None) -> None:
        """
        Create the debit requests in Odoo for all the debit
        transactions performed since the last check.
        """
        # For each transaction received for each alternative currency:
        # - retrieve the transaction id
        # - check if any debit request exists with this transaction id
        # - if yes, do nothing
        # - if no, create a new debit request
        self.ensure_one()
        for transaction in self._retrieve_last_debit_transactions(start, end):
            self._assert_transaction_valid(transaction)

            ## replace sender by wallet_id

            wallet_ids = self.env["res.wallet"].search(
                [("name", "=", transaction["sender"])],
            )
            if len(wallet_ids) == 0:
                _logger.warning(
                    "No wallet found for debit transaction %r (Sender requested: %r)"
                    % (transaction["transaction_id"], transaction["sender"])
                )
                continue
            if len(wallet_ids) > 1:
                raise ValueError(
                    "Too many wallets found for debit transaction %r (Sender requested: %r)"
                    % (transaction["transaction_id"], transaction["sender"])
                )
            transaction["wallet_id"] = wallet_ids[0].id
            del transaction["sender"]

            ## normalize date to UTC and remove timezone

            transaction["transaction_date"] = datetime.utcfromtimestamp(
                transaction["transaction_date"].timestamp(),
            )

            ## check if a debit request already exists for this transaction

            debit_requests = self.env["debit.request"].search(
                [("transaction_id", "=", transaction["transaction_id"])],
            )
            if len(debit_requests) > 0:
                if len(debit_requests) > 1:
                    msg = (
                        "Inconsistency in debit request database, "
                        "many debit_request exists for transaction id {}".format(
                            transaction["transaction_id"],
                        )
                    )
                    raise ValueError(
                        msg,
                    )
                ## is this debit request for the same transaction ?
                for field in ["wallet_id", "amount", "transaction_date"]:
                    debit_request_value = getattr(debit_requests[0], field)
                    if field.endswith("_id"):
                        debit_request_value = debit_request_value.id
                    if debit_request_value != transaction.get(field):
                        msg = (
                            "Debit request already exists with different values for transaction {}"
                            "(id:{} has different {} value ({}))".format(
                                transaction["transaction_id"],
                                debit_requests[0].id,
                                field,
                                debit_request_value,
                            )
                        )
                        raise ValueError(
                            msg,
                        )
                _logger.info(
                    "Debit request already exists for transaction {}, ignoring.".format(
                        transaction["transaction_id"],
                    ),
                )
                continue

            transaction["active"] = True

            request = self.env["debit.request"].create(transaction)

            _logger.info(
                "Debit request created for wallet {} on transaction {}".format(
                    request.wallet_id,
                    transaction["transaction_id"],
                ),
            )

    def _retrieve_last_debit_transactions(self, start=None, end=None):
        """TO OVERIDE in digital currency backend dedicated add-ons
        A list of transactions (dictionary) is expected, with the following data:
        - sender: the Odoo name of the wallet concerned by the debit request,
        - amount: the amount debited from the wallet,
        - tx_id: the transaction ID in the digital currency backend
        - tx_timestamp: the timestamp of the transaction.
        """
        yield from []
