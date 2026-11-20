import logging
import re
import unicodedata
from random import randint

from odoo import api, fields, models
from odoo.exceptions import AccessDenied, MissingError, UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

_logger = logging.getLogger(__name__)

LABEL_MAX_LENGTH = 30
# Letters and digits (any script), with spaces, hyphens and apostrophes
# between them: a name starts and ends with a letter or a digit. Keep in
# line with LokAPI's ``walletLabel.ts``:
# /^[\p{L}\p{N}](?:[\p{L}\p{N} '-]*[\p{L}\p{N}])?$/u
LABEL_PATTERN = re.compile(r"[^\W_](?:(?:[^\W_]|[ '-])*[^\W_])?")


class ResWallet(models.Model):
    """Object in Odoo which match a wallet in an alternative currency."""

    _name = "res.wallet"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _description = "Wallet"

    type = fields.Selection(
        related="alt_currency_id.engine",
        string="Type",
        required=True,
    )

    name = fields.Char("Name", required=True)
    label = fields.Char(
        "Label",
        tracking=True,
        help="Public name shown to the owner and to people who pay this "
        f"wallet. Letters, digits, spaces, hyphens and apostrophes, at most "
        f"{LABEL_MAX_LENGTH} characters, unique among the owner's wallets of "
        f"the same currency.",
    )
    alt_currency_id = fields.Many2one(
        "res.alt.currency",
        string="Currency",
        required=True,
        tracking=True,
    )
    ident = fields.Char("Wallet Ident", store=True, tracking=True)
    uri = fields.Char("Wallet URI", compute="_compute_wallet_uri", store=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    partner_public_name = fields.Char(
        "Partner Public Name",
        store=True,
        compute="_compute_partner_name",
    )
    status = fields.Selection(
        [
            ("inactive", "Inactive"),
            ("to_confirm", "To Confirm"),
            ("active", "Active"),
            ("blocked", "Blocked"),
        ],
        string="Status",
        store=True,
        compute="_compute_status",
        tracking=True,
    )
    partner_id = fields.Many2one(
        "res.partner",
        string="Partner",
        required=True,
        tracking=True,
    )
    is_reconversion_allowed = fields.Boolean(
        "Is Reconversion Allowed?",
        readonly=True,
        compute="_compute_is_reconversion_allowed",
    )
    is_topup_allowed = fields.Boolean(
        "Is Topup Allowed ?", readonly=True, compute="_compute_is_topup_allowed"
    )
    is_payment_request_allowed = fields.Boolean(
        "Is Payment Request Allowed ?",
        readonly=True,
        compute="_compute_is_payment_request_allowed",
    )
    tag_ids = fields.Many2many("wallet.tag", string="Tags", tracking=True)
    hide_in_search_results = fields.Boolean("Hide in search results")
    favorite_user_ids = fields.Many2many(
        "res.users",
        "wallet_favorite_user_rel",
        "wallet_id",
        "user_id",
        string="Favorite of",
        help="Users who marked this wallet as a favorite recipient.",
    )

    @api.depends("alt_currency_id", "ident")
    def _compute_wallet_uri(self):
        for wallet in self:
            wallet.uri = f"{wallet.alt_currency_id.uri}/wallet/{wallet.ident}"

    def _update_search_data(self, currency_uris):
        # Initiate lists
        data = {}
        currencies = self.env["res.alt.currency"].search(
            [
                ("active", "=", True),
                ("uri", "in", currency_uris)
            ]
        )
        for cur in currencies:
            data[f"{cur.engine}:{cur.ident}"] = []

        # Add backend_uris's data
        for wallet in self:
            cur = wallet.alt_currency_id
            if cur.uri in currency_uris:
                data[f"{cur.engine}:{cur.ident}"].append(wallet.ident)

        return data

    def _get_public_labels(self, currency_uris):
        """Names of these wallets only, grouped like ``monujo_backends``."""
        labels = {}
        for wallet in self:
            currency = wallet.alt_currency_id
            if currency.active and currency.uri in currency_uris and wallet.label:
                labels.setdefault(f"{currency.engine}:{currency.ident}", {})[
                    wallet.ident
                ] = wallet.label
        return labels

    def _filter_with_siblings(self):
        """Return those of these wallets whose owner has several wallets.

        Only the active wallets of the same currency count, those the
        recipient search lists. An app names the wallet of such an owner
        under the owner's name, and shows the owner alone otherwise.
        """
        wallets = self.sudo()
        groups = wallets.read_group(
            [
                ("partner_id", "in", wallets.partner_id.ids),
                ("alt_currency_id", "in", wallets.alt_currency_id.ids),
                ("status", "=", "active"),
            ],
            ["partner_id", "alt_currency_id"],
            ["partner_id", "alt_currency_id"],
            lazy=False,
        )
        several = {
            (group["partner_id"][0], group["alt_currency_id"][0])
            for group in groups
            if group["__count"] > 1
        }
        return wallets.filtered(
            lambda w: (w.partner_id.id, w.alt_currency_id.id) in several
        )

    def _filter_favorites(self):
        """Return those of these wallets that are favorites of the current user."""
        return self.sudo().search(
            [("id", "in", self.ids), ("favorite_user_ids", "in", self.env.uid)]
        )

    def _get_favorite_idents(self, currency_uris):
        """Idents of the current user's favorites among these wallets.

        Grouped like ``monujo_backends``. Only currencies with a favorite
        wallet are listed.
        """
        favorites = {}
        for wallet in self._filter_favorites():
            currency = wallet.alt_currency_id
            if currency.active and currency.uri in currency_uris:
                favorites.setdefault(f"{currency.engine}:{currency.ident}", []).append(
                    wallet.ident
                )
        return favorites

    def _set_favorite(self, is_favorite):
        """Add these wallets to the current user's favorites, or remove them.

        A favorite belongs to the user, whatever wallet the user pays from.
        """
        command = 4 if is_favorite else 3
        self.sudo().write({"favorite_user_ids": [(command, self.env.uid)]})

    def _move_favorites_to(self, target):
        """Give the favorite marks of these wallets to ``target``, if any."""
        users = self.favorite_user_ids
        if not users or not target:
            return
        target.favorite_user_ids = [(4, user.id) for user in users]
        self.write({"favorite_user_ids": [(5, 0, 0)]})

    def _hand_over_favorites(self):
        """Give the favorite marks of these archived wallets to their successor.

        A person replacing a wallet, for instance after losing its password,
        stays in the favorites of the people who pay that person: the marks
        go to the newest non-archived wallet the owner has in the same
        currency. Without such a wallet they stay on the archived wallet
        until one is created (see ``_take_over_favorites``).
        """
        for wallet in self.sudo():
            if not wallet.favorite_user_ids:
                continue
            successor = self.sudo().search(
                [
                    ("partner_id", "=", wallet.partner_id.id),
                    ("alt_currency_id", "=", wallet.alt_currency_id.id),
                    ("id", "!=", wallet.id),
                ],
                order="id desc",
                limit=1,
            )
            wallet._move_favorites_to(successor)

    def _take_over_favorites(self):
        """Give these new wallets the favorite marks left on archived ones.

        Marks only stay on an archived wallet when its owner had no other
        wallet in that currency to receive them.
        """
        for wallet in self.sudo().filtered("active"):
            archived = self.sudo().with_context(active_test=False).search(
                [
                    ("partner_id", "=", wallet.partner_id.id),
                    ("alt_currency_id", "=", wallet.alt_currency_id.id),
                    ("active", "=", False),
                    ("favorite_user_ids", "!=", False),
                ]
            )
            archived._move_favorites_to(wallet)

    @api.model
    def _normalize_label(self, label):
        """Return ``label`` as stored: NFC, trimmed, single spaces; or False.

        The typographic apostrophe typed by phone keyboards is stored as a
        plain one, so that both spellings are one name.

        Error messages about labels start with a stable code in brackets
        (``[label-...]``) that clients map to their own texts.
        """
        if not label:
            return False
        label = unicodedata.normalize("NFC", label).replace("\u2019", "'")
        label = " ".join(label.split())
        return label or False

    def _find_label_clash(self, label):
        """Return another non-archived wallet of the same owner named ``label``.

        Only the wallets of this wallet's currency are compared: a person
        may use one name in two currencies. The comparison ignores case
        and spacing. It runs as superuser so that record rules cannot hide
        a sibling wallet.
        """
        self.ensure_one()
        key = (self._normalize_label(label) or "").lower()
        if not key:
            return self.browse()
        siblings = self.sudo().search(
            [
                ("partner_id", "=", self.partner_id.id),
                ("alt_currency_id", "=", self.alt_currency_id.id),
                ("id", "!=", self.id),
                ("label", "!=", False),
            ]
        )
        return siblings.filtered(
            lambda w: (self._normalize_label(w.label) or "").lower() == key
        )[:1]

    # Only "label" triggers the check: names saved before these rules stay
    # valid until edited. No SQL unique index, as names are compared after
    # normalisation and archived wallets are ignored.
    @api.constrains("label")
    def _check_label(self):
        for wallet in self:
            label = wallet.label
            if not label:
                continue
            if len(label) > LABEL_MAX_LENGTH:
                msg = (
                    f"[label-too-long] A wallet name is limited to "
                    f"{LABEL_MAX_LENGTH} characters."
                )
                raise ValidationError(msg)
            if not LABEL_PATTERN.fullmatch(label):
                msg = (
                    "[label-invalid-characters] A wallet name may only contain "
                    "letters, digits, spaces, hyphens and apostrophes, and "
                    "starts and ends with a letter or a digit."
                )
                raise ValidationError(msg)
            if wallet._find_label_clash(label):
                msg = (
                    f"[label-not-unique] The owner already has a wallet "
                    f"named {label!r} in this currency."
                )
                raise ValidationError(msg)

    @api.constrains("partner_id", "alt_currency_id", "active")
    def _check_technical_partner_wallets(self):
        """A technical partner keeps a single wallet in each of its currencies."""
        for wallet in self.filtered("active"):
            wallet.alt_currency_id._check_technical_wallet_partners(wallet.partner_id)

    @api.depends("name", "type")
    def _compute_status(self):
        pass

    @api.depends("partner_id.public_profile_id", "partner_id.public_profile_id.name")
    def _compute_partner_name(self):
        for record in self:
            if record.partner_id.public_profile_id:
                record.partner_public_name = record.partner_id.public_profile_id.name

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if "label" in vals:
                vals["label"] = self._normalize_label(vals["label"])
        res = super(ResWallet, self).create(vals_list)
        for wallet in self:
            if wallet.type == "foo":
                wallet.ident = wallet.id
        res._take_over_favorites()
        return res

    def write(self, vals):
        if "label" in vals:
            vals = dict(vals, label=self._normalize_label(vals["label"]))
        archived = self.browse()
        if "active" in vals and not vals["active"]:
            archived = self.filtered("active")
        res = super().write(vals)
        archived._hand_over_favorites()
        return res

    def get_by_name(self, name: str):
        """Returns wallet object matching the name given"""
        ## XXXvlab: temporary hack to make cyclos ident work
        if "@" in name:
            name = name.split("@", 1)[0]
        return self.search([("name", "=", name)])

    @api.model
    def _get_archived_wallet_contacts(self, addresses, wallet_type, identifier_field):
        """Resolve archived wallet owners for addresses missing from active lookups.

        Backend services supply their wallet type and identifier field. Only
        active contacts are returned, with the newest wallet record taking
        precedence when several archived wallets share an address.
        """
        if not addresses:
            return {}
        ## Portal users cannot read other members' partners: search as
        ## superuser, only the partner id and public name are returned.
        wallets = self.sudo().with_context(active_test=False).search(
            [
                ("active", "=", False),
                ("type", "=", wallet_type),
                (identifier_field, "in", list(addresses)),
                ("partner_id.active", "=", True),
            ],
            order="id desc",
        )
        contacts = {}
        for wallet, info in wallets._get_contact_info().items():
            contacts.setdefault(wallet[identifier_field], info)
        return contacts

    def _get_contact_info(self):
        """Return what the app shows about these wallets, by wallet, when
        they are the counterpart of a transaction.

        The wallet name tells apart the wallets of an owner who has
        several, which ``wallet_has_siblings`` tells: the app shows the
        owner alone otherwise. The name is public, like in the recipient
        search, and empty for a wallet without name.
        """
        with_siblings = self._filter_with_siblings()
        return {
            wallet: {
                "partner_id": wallet.partner_id.id,
                "public_name": wallet.partner_id.public_name,
                "wallet_label": wallet.label or "",
                "wallet_has_siblings": wallet in with_siblings,
            }
            for wallet in self
        }

    @api.model
    def get_by_uri(self, wallet_uri):
        """Resolve a wallet URI to a single active wallet record.

        The wallet URI format is
        ``{engine}://{currency_ident}/wallet/{wallet_ident}``.

        Args:
            wallet_uri: full wallet URI string.

        Returns:
            Single ``res.wallet`` record.

        Raises:
            odoo.exceptions.MissingError: if no active wallet
                matches the URI.
        """
        wallet = self.search(
            [
                ("uri", "=", wallet_uri),
                ("active", "=", True),
                ("status", "=", "active"),
            ]
        )
        if not wallet:
            raise MissingError(f"Wallet not found for URI '{wallet_uri}'")
        return wallet

    @api.model
    def _get_sender_wallet(self, partner, wallet_ref=None, currency_uris=None):
        """Resolve the wallet ``partner`` pays from.

        Candidates are the partner's non-archived wallets with an active
        status, restricted to ``currency_uris`` when given.

        Args:
            partner: ``res.partner`` record owning the sender wallet.
            wallet_ref: optional wallet name (``{engine}:{wallet_ident}``)
                or wallet URI
                (``{engine}://{currency_ident}/wallet/{wallet_ident}``).
                When given, it must designate exactly one candidate.
                Otherwise the partner's single candidate is used.
            currency_uris: optional iterable of currency URIs.

        Returns:
            ``res.wallet`` record, empty when no ``wallet_ref`` is given
            and the partner has no candidate wallet.

        Raises:
            odoo.exceptions.AccessDenied: if ``wallet_ref`` does not
                designate exactly one candidate (HTTP 403).
            odoo.exceptions.UserError: if no ``wallet_ref`` is given and
                several candidates remain (HTTP 400).

        Never raises ``MissingError``: its HTTP 404 is read by LokAPI's
        transaction check as "endpoint not supported" and turned into
        an allowed transaction.
        """
        domain = [
            ("partner_id", "=", partner.id),
            ("active", "=", True),
            ("status", "=", "active"),
        ]
        if currency_uris is not None:
            domain.append(("alt_currency_id.uri", "in", list(currency_uris)))
        if wallet_ref:
            if "/wallet/" in wallet_ref:
                domain.append(("uri", "=", wallet_ref))
            else:
                ## XXXvlab: temporary hack to make cyclos ident work
                ## (same as ``get_by_name``)
                domain.append(("name", "=", wallet_ref.split("@", 1)[0]))
        wallets = self.search(domain)
        if wallet_ref:
            if not wallets:
                msg = (
                    f"Sender wallet '{wallet_ref}' is not an active wallet "
                    "of the current user."
                )
                raise AccessDenied(msg)
            if len(wallets) > 1:
                msg = (
                    f"Sender wallet '{wallet_ref}' does not uniquely identify "
                    "an active wallet of the current user. Use its full "
                    "wallet URI."
                )
                raise AccessDenied(msg)
        elif len(wallets) > 1:
            msg = "Several sender wallets found, the sender wallet must be specified."
            raise UserError(msg)
        return wallets

    def get_auth_context(self):
        """Return backend-specific auth enrichment data for this wallet.

        Called after structural checks (currency exists, caller owns
        an active wallet) have passed.  The caller's existence is
        already proven — this method only adds backend-specific data.

        Override in financial backend add-ons to populate
        backend-namespaced keys (e.g. ``comchain_perms``).
        Values MUST be tuples (not sets) because Odoo may serialize
        ``env.context`` in RPC/caching paths.

        Returns:
            dict: empty in base, enriched by backend overrides.
        """
        self.ensure_one()
        return {}

    def get_authorized_actions(self):
        """Return coarse-grained actions available on this wallet.

        Actions are the interface between the generic currency service
        and backend-specific permission systems.  They split into:

        *Admin actions* (what this wallet can do **to other wallets**
        or administratively):

        - ``validate-credit-request``
        - ``search-all-recipients``
        - ``activate``

        *User actions* (what this wallet can do **for itself**):

        - ``reconvert`` — wallet is allowed to convert LCC back to €,
          per the ``reconversion.rule`` table.

        Admin endpoints gate on admin actions only (see
        :data:`services.gate.ANY_ADMIN_ACTION`).  User actions must
        never appear in admin gates — that is why they are listed but
        kept categorically distinct.

        Override in financial backend add-ons to read
        backend-namespaced keys from ``self.env.context`` and map
        them to admin action strings.  Backend overrides should call
        ``super().get_authorized_actions()`` and merge their
        additions into the returned list.

        Returns:
            list: sorted action strings.
        """
        self.ensure_one()
        actions = []
        if self.is_reconversion_allowed:
            actions.append("reconvert")
        return sorted(actions)

    def get_wallet_data(self):
        """Returns wallet informations
        Need to be overrided by financial backend add-ons"""
        return []

    def get_wallet_json_data(self):
        """Returns normalized wallet data in JSON.
        By default, and if no wallet in self, only return alt_currency json data.
        Need to be overrided by financial backend add-ons."""
        data = self.alt_currency_id.get_currency_json_data()
        if self.type == "foo":
            data["accounts"].append(
                {
                    "wallet_uri": self.uri,
                    "label": self.label or "",
                    "active": self.status == "active",
                    "is_topup_allowed": self.is_topup_allowed,
                    "is_payment_request_allowed": self.is_payment_request_allowed,
                }
            )
        return data

    def _credit_wallet(self, amount):
        """Send credit request to the financial backend"""
        res = {
            "success": False,
            "response": "Nothing done - Please install financial backend Odoo add-on.",
        }
        return res

    def _get_wallet_balance(self):
        """Returns wallet balance
        Need to be overrided by financial backend add-ons"""
        res = {
            "success": False,
            "response": "No data - Please install financial backend Odoo add-on.",
        }
        return res

    def get_wallet_commission_rule(self):
        self.ensure_one()
        rules = self.env["commission.rule"].search(
            [("active", "=", True)], order="sequence"
        )
        return next(
            (
                rule
                for rule in rules
                if self.search(safe_eval(rule.wallet_domain) + [("id", "=", self.id)])
            ),
            None,
        )

    def get_first_matching_restriction_rule(self):
        self.ensure_one()
        rules = self.env["wallet.restriction.rule"].search(
            [("active", "=", True)], order="sequence"
        )
        for rule in rules:
            if not rule.sender_wallet_domain:  # it means all senders are concerned
                return rule
            domain = safe_eval(rule.sender_wallet_domain) + [("id", "=", self.id)]
            if self.search(domain, limit=1):
                return rule
        return None

    def _compute_is_reconversion_allowed(self):
        ## A rule tells what a wallet may do, whoever asks: its domain may
        ## filter on the owner, whom other portal users cannot read, so it
        ## is evaluated as superuser.  Same for the two computes below.
        Wallet = self.sudo()
        all_rules = self.env["reconversion.rule"].search(
            [("active", "=", True)], order="sequence"
        )
        for record in self:
            # By default, reconversion is NOT allowed
            record.is_reconversion_allowed = False
            for rule in all_rules:
                if Wallet.search(
                    safe_eval(rule.wallet_domain or "[]") + [("id", "=", record.id)]
                ):
                    record.is_reconversion_allowed = rule.is_reconversion_allowed
                    # We stop after the first rule matched
                    break

    def _compute_is_topup_allowed(self):
        Wallet = self.sudo()
        all_rules = self.env["topup.rule"].search(
            [("active", "=", True)], order="sequence"
        )
        for record in self:
            # By default, topup is allowed
            record.is_topup_allowed = True
            for rule in all_rules:
                if Wallet.search(
                    safe_eval(rule.wallet_domain or "[]") + [("id", "=", record.id)]
                ):
                    record.is_topup_allowed = rule.is_topup_allowed
                    # We stop after the first rule matched
                    break

    def _compute_is_payment_request_allowed(self):
        Wallet = self.sudo()
        all_rules = self.env["payment.request.allowed.rule"].search(
            [("active", "=", True)], order="sequence"
        )
        for record in self:
            # By default, payment request is NOT allowed
            record.is_payment_request_allowed = False
            for rule in all_rules:
                if Wallet.search(
                    safe_eval(rule.wallet_domain or "[]") + [("id", "=", record.id)]
                ):
                    record.is_payment_request_allowed = (
                        rule.is_payment_request_allowed
                    )
                    # We stop after the first rule matched
                    break


class WalletTag(models.Model):
    _description = "Wallet Tags"
    _name = "wallet.tag"
    _order = "name"

    def _get_default_color(self):
        return randint(1, 11)

    name = fields.Char(string="Tag Name", required=True, translate=True)
    color = fields.Integer(string="Color", default=_get_default_color)
    active = fields.Boolean(
        default=True,
        help="The active field allows you to hide the category without removing it.",
    )
