import logging
import re

from odoo.exceptions import (
    AccessDenied,
    MissingError,
)
from odoo.http import request
from odoo.osv import expression
from ..tools import (
    WALLET_ACCOUNTS_MANAGER,
    WALLET_FULL_MANAGER,
    require_group,
    transform_backend_keys_in_currency_uris,
)
from odoo.addons.base_rest import restapi
from odoo.addons.base_rest.components.service import to_bool, to_int
from odoo.addons.base_rest_datamodel.restapi import Datamodel
from odoo.addons.component.core import Component

_logger = logging.getLogger(__name__)

VALIDATE_CREDIT_REQUEST = "validate-credit-request"


def _recipient_order_normalize(order):
    """Filters API's order to res.wallet order."""
    ORDER_CONV = {
        "name": "partner_public_name",
    }
    new_orders = []
    for order_part in order.split(","):
        _logger.debug(f"order_part: {order_part}")
        olabel_odirection = order_part.strip().split(" ", 1)
        olabel = olabel_odirection[0]
        if olabel not in ORDER_CONV:
            _logger.debug(f"ignore: {olabel}")
            continue  # ignore
        _logger.debug(f"add: {olabel} -> {ORDER_CONV[olabel]}")
        new_orders.append(" ".join([ORDER_CONV[olabel], *olabel_odirection[1:]]))
    return ", ".join(new_orders)


class PartnerService(Component):
    _inherit = "base.rest.service"
    _name = "partner.service"
    _usage = "partner"
    _collection = "lokavaluto.private.services"
    _description = """
        Partner Services
        Access to the partner services is only allowed to authenticated users.
        If you are not authenticated go to <a href='/web/login'>Login</a>
    """

    def backend_credentials(self):
        """This method is used to authenticate and get the token for the user on mobile app."""
        return self.env.user.partner_id.get_partner_wallets_credentials()

    @restapi.method(
        [(["/report-contact-info"], "GET")],
    )
    def report_contact_info(self):
        def contact_info(p):
            res = {
                "name": p.name,
                "street": p.street,
                "street2": p.street2,
                "city": p.city,
                "zip": p.zip,
                "email": p.email,
                "phone": p.phone,
                "mobile": p.mobile,
                "website": p.website,
            }
            if hasattr(p, "logo"):
                res["logo"] = p.logo
            return res

        company_id = self.env.user.company_id
        return {
            "issuer": contact_info(company_id),
            "user": contact_info(self.env.user.partner_id),
        }

    @restapi.method(
        [(["/credit-requests"], "GET")],
        input_param=Datamodel("partner.credit.requests.get.param"),
    )
    def credit_requests(self, partner_credit_requests_get_param):
        """Return the pending top-ups of the requested currencies.

        Only to those who may validate them: wallet full managers, and
        on each currency the holders of a wallet allowed to validate
        credit requests.  Other currencies are left out.
        """
        partner = self.env.user.partner_id
        backend_keys = set(partner.backends()) & set(
            partner_credit_requests_get_param.backend_keys,
        )
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)
        if not self.env.user.has_group(WALLET_FULL_MANAGER):
            validator_uris = {
                wallet.alt_currency_id.uri
                for wallet in partner.lcc_backend_ids
                if VALIDATE_CREDIT_REQUEST in wallet.get_authorized_actions()
            }
            currency_uris = [uri for uri in currency_uris if uri in validator_uris]

        # Retrieve all the credit requests of the requested currencies
        credit_requests = (
            self.env["credit.request"]
            .sudo()
            .search(
                [
                    ("alt_currency_id.uri", "in", currency_uris),
                    ("state", "in", ["pending"]),
                ],
                ## Requests created in one transaction share their
                ## ``create_date``: the id orders them.
                order="create_date desc, id desc",
            )
        )
        # Retrieve credit requests data
        credit_request_list = [
            self._get_credit_request_data(cr) for cr in credit_requests
        ]
        return credit_request_list

    @restapi.method(
        [(["/pending-topup"], "GET")],
    )
    def pending_topup(self):
        pending_topup_list = []
        backend_keys = request.params["backend_keys"]
        partner = self.env.user.partner_id

        ## Wallet keys (ie: comchain:1f234...7fabb) designate one wallet
        ## of the user, as sent by LokAPI, while backend keys
        ## (ie: comchain:Lemanopolis) designate all its wallets of a
        ## currency.
        wallet_keys = []
        cleaned_backend_keys = []
        for backend_key in backend_keys:
            match = re.match(
                r"^(cyclos|comchain):(-?[0-9a-f]{12,})(@.+)?$", backend_key
            )
            if match:
                wallet_keys.append((match.group(1), match.group(2)))
                continue
            cleaned_backend_keys.append(backend_key)

        backend_keys = set(partner.backends()) & set(cleaned_backend_keys)
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)

        Wallet = self.env["res.wallet"]
        wallets = Wallet.search(
            [
                ("alt_currency_id.uri", "in", currency_uris),
                ("partner_id.id", "=", partner.id),
            ],
        )
        for engine, ident in wallet_keys:
            wallets |= Wallet.search(
                [
                    ("alt_currency_id.engine", "=", engine),
                    ("ident", "=", ident),
                    ("partner_id.id", "=", partner.id),
                ],
            )
        CreditRequestSU = self.env["credit.request"].sudo()
        for wallet in wallets:
            pending_topup_list += [
                self._get_credit_request_data(cr)
                for cr in CreditRequestSU.search(
                    [
                        ("wallet_id", "=", wallet.id),
                        ("state", "in", ["open", "pending", "error"]),
                    ],
                    order="create_date desc",
                )
            ]

        return pending_topup_list

    @restapi.method(
        [(["/remove-pending-topup"], "POST")],
    )
    def remove_pending_topup(self) -> bool:
        try:
            order_id = request.params["order_id"]
        except KeyError:
            msg = "value for 'order_id' not found"
            raise MissingError(msg)
        try:
            int(order_id)
        except ValueError:
            msg = "value for 'order_id' should be an integer"
            raise MissingError(msg)

        credit_ids = self.env["credit.request"].search([("order_id", "=", order_id)])
        if len(credit_ids) == 0:
            msg = f"No top-up found to cancel for given order_id ({order_id!r})"
            raise MissingError(
                msg,
            )
        for credit in credit_ids:
            if (
                credit.requester_id
                and credit.requester_id.id != self.env.user.partner_id.id
            ):
                msg = f"You can not remove credit request {credit.id} as you are not the requester."
                raise AccessDenied(
                    msg,
                )
        credit_ids.sudo().unlink()
        return True

    @restapi.method(
        [(["/validate-credit-request"], "POST")],
        input_param=Datamodel("partner.validate.credit.requests.param"),
    )
    def validate_credit_requests(self, partner_credit_requests_get_param) -> bool:
        require_group(self.env, WALLET_FULL_MANAGER)
        request_ids = set(partner_credit_requests_get_param.ids)
        requests = self.env["credit.request"].search(
            [("id", "in", list(request_ids))]
        )
        ## Requests out of the caller's reach are refused, not skipped.
        missing = request_ids - set(requests.ids)
        if missing:
            raise MissingError(f"Credit requests not found: {sorted(missing)}")
        requests.validate()
        return True

    @restapi.method(
        [(["/reconversions"], "POST")],
        input_param=Datamodel("partner.reconversions"),
    )
    def reconversions(self, params):
        """Return the reconversions status for transactions matching Odoo debit requests.
        Possible values in the dictionnary: the matching debit_request state
        If no debit request matching the transactions (too many or no requests found), the transaction is not returned.
        """
        txs_list = params.transactions
        res = {}
        ## A wallet history shows transactions of other members too (e.g.
        ## reconversions received by the safe wallet): their debit requests
        ## are read as superuser, only their state is returned.
        DebitRequest = self.env["debit.request"].sudo()
        for tx_id in txs_list:
            ## tx_id are expected to be like these:
            ##   cyclos://cyclos.mydomain.org:80/tx/-12039473747344
            ##   comchain://Lemanopolis/tx/0x1234567890abcdef
            ##
            ## Which is BACKEND_ID/tx/TRANSACTION_ID

            m = re.match(
                r"^(?P<engine>[^/:]+)://(?P<ident>[^/]+)/tx/(?P<tx_id>.+)$",
                tx_id,
            )
            if not m:
                _logger.error(f"Invalid transaction id {tx_id}")
                continue
            currency_uri = "{}://{}".format(
                m.group("engine"),
                m.group("ident"),
            )
            backend_tx_id = m.group("tx_id")
            debit_requests = DebitRequest.search(
                [
                    ("alt_currency_id.uri", "=", currency_uri),
                    ("transaction_id", "=", backend_tx_id),
                ],
            )
            if len(debit_requests) != 1:
                _logger.error(
                    f"Impossible to match a debit request for transaction {tx_id}: {len(debit_requests)} requests found",
                )
                continue
            res[tx_id] = debit_requests[0].state
        return res

    @restapi.method(
        [(["/<int:rpid>/get", "/<int:rpid>"], "GET")],
    )
    def get(self, rpid):
        """Return profile information.

        Portal users cannot read other members' partners: the lookup runs
        as superuser, restricted to the caller and to wallet owners, and
        only returns public profile data.
        """
        own_partner_id = self.env.user.partner_id.id
        partners = (
            self.env["res.partner"]
            .sudo()
            .search(
                [
                    ("active", "=", True),
                    ("id", "=", rpid or own_partner_id),
                    "|",
                    ("id", "=", own_partner_id),
                    ("lcc_backend_ids", "!=", False),
                ],
            )
        )
        if len(partners) == 0:
            msg = "No partner found - please check your request"
            raise MissingError(msg)
        if not partners[0].public_profile_id:
            msg = "Partner %r (id: %d) doesn't have a public profile"
            raise MissingError(
                msg,
                partners[0].name,
                partners[0].id,
            )

        return partners[0].lcc_profile_info()[0]

    @restapi.method(
        [(["/partner_search", "/search"], "GET")],
        input_param=Datamodel("partner.search.info"),
    )
    def search_recipients(self, recipients_search_info):
        """Search recipients, excluding self and safe wallets."""
        extra_domain = [
            ("status", "=", "active"),
            ("partner_id.id", "!=", self.env.user.partner_id.id),
            ("hide_in_search_results", "=", False),
        ]
        # Exclude safe wallets
        backend_keys = set(self.env.user.partner_id.backends()) & set(
            recipients_search_info.backend_keys,
        )

        # Transform backend_keys in backend_URI if needed
        # TO BE REMOVED once Monujo sends URIs through the API
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)
        alt_currency_ids = self.env["res.alt.currency"].search(
            [("uri", "in", currency_uris)],
        )
        for alt_currency in alt_currency_ids:
            for safe_wallet_partner in alt_currency._safe_wallet_partners():
                extra_domain.append(("partner_id.id", "!=", safe_wallet_partner.id))

        return self._search_recipients_common(
            backend_keys=recipients_search_info.backend_keys,
            value=recipients_search_info.value,
            offset=recipients_search_info.offset,
            limit=recipients_search_info.limit,
            order=recipients_search_info.order,
            website_url=recipients_search_info.website_url,
            sender_wallet_ident=recipients_search_info.sender_wallet_ident,
            apply_restriction_rules=True,
            extra_domain=extra_domain,
        )

    @restapi.method(
        [(["/get_recipient_by_uri"], "GET")],
    )
    def search_recipient_by_uri(self):
        """Search recipient by uri."""
        recipient_id = request.params["data"]["rp"]
        backend_keys = set(self.env.user.partner_id.backends()) & set(
            request.params["backend_keys"],
        )
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)
        ## XXXvlab: temporary fix to work with cyclos
        if "@" in request.params["data"]["rpb"]:
            request.params["data"]["rpb"] = request.params["data"]["rpb"].split("@", 1)[
                0
            ]

        domain = [
            ("status", "=", "active"),
            ("alt_currency_id.uri", "in", currency_uris),
            ("partner_id.active", "=", True),
            ("partner_id.is_main_profile", "=", True),  # only main profiles
        ]
        try:
            ## Portal users cannot read other members' partners: search as
            ## superuser, the result only exposes public profile data.
            recipients = self.env["res.wallet"].sudo().search(
                [
                    ("partner_id.id", "=", recipient_id),
                    ("name", "=", request.params["data"]["rpb"]),
                    *domain,
                ],
            )
        except e:
            msg = "An error occured while searching recipient."
            raise MissingError(msg, e)

        if len(recipients) == 0:
            msg = "No recipient found given partner id."
            raise MissingError(msg)
        if len(recipients) > 1:
            msg = "Too many recipients found given partner id."
            raise MissingError(msg)

        partner = recipients[0].partner_id
        recipient = partner.lcc_profile_info()[0]
        recipient["monujo_backends"] = partner.lcc_backend_ids._update_search_data(
            currency_uris
        )

        recipient["wallet_labels"] = recipients._get_public_labels(currency_uris)
        # The wallets listed in ``monujo_backends``; older apps only know
        # ``is_favorite``, which describes the requested wallet.
        recipient["wallet_favorites"] = partner.lcc_backend_ids._get_favorite_idents(
            currency_uris
        )
        recipient["is_favorite"] = bool(
            recipients._get_favorite_idents(currency_uris)
        )

        return recipient

    @restapi.method(
        [
            (
                [
                    "/pending-wallets",
                ],
                "GET",
            ),
        ],
        input_param=Datamodel("account.search.info"),
    )
    def pending_wallets(self, account_search_info):
        require_group(self.env, WALLET_ACCOUNTS_MANAGER)
        _logger.debug(f"PARAMS: {account_search_info}")
        backend_keys = self.env.user.partner_id.backends() & set(
            account_search_info.backend_keys,
        )
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)
        return self._pending_wallets(currency_uris, account_search_info)

    def _pending_wallets(self, currency_uris, params):
        """Group only pending wallets, without restoring their active siblings."""
        recipients = self.env["res.wallet"].search(
            [
                ("status", "=", "to_confirm"),
                ("alt_currency_id.uri", "in", currency_uris),
            ],
        )

        partners = self.env["res.partner"].search(
            [("id", "in", recipients.mapped("partner_id.id"))],
            limit=params.limit or 0, offset=params.offset or 0,
            order=params.order or "name",
        )
        return self._get_recipient_rows(recipients, currency_uris, partners)

    @restapi.method(
        [
            (
                [
                    "/accounts",
                ],
                "GET",
            ),
        ],
        input_param=Datamodel("account.search.info"),
    )
    def old_pending_wallets(self, account_search_info):
        _logger.warning(
            "Deprecated API entrypoint /accounts called (should use /pending-wallets)",
        )
        return self.pending_wallets(account_search_info)

    @restapi.method(
        [(["/<int:id>/favorite/set"], "PUT")],
    )
    def set_favorite(self, _id) -> bool:
        """Set all the wallets of a partner as favorites.

        Kept for apps that do not know favorites are set on wallets (see
        ``/wallet/<wallet_ident>/favorite/set``).
        """
        partner = self._get(_id)
        partner.write({"favorite_user_ids": [(4, self.env.uid)]})
        partner.lcc_backend_ids._set_favorite(True)
        return True

    @restapi.method(
        [(["/<int:id>/favorite/unset"], "PUT")],
    )
    def unset_favorite(self, _id) -> bool:
        """Remove all the wallets of a partner from the favorites.

        Kept for apps that do not know favorites are set on wallets (see
        ``/wallet/<wallet_ident>/favorite/unset``).
        """
        partner = self._get(_id)
        partner.write({"favorite_user_ids": [(3, self.env.uid)]})
        partner.lcc_backend_ids._set_favorite(False)
        return True

    @restapi.method(
        [(["/<int:id>/favorite/toggle"], "PUT")],
    )
    def new_toggle_favorite(self, _id):
        """Toggle all the wallets of a partner as favorites/not favorites.

        The partner counts as favorite when one of its wallets is, as in
        the recipient rows.
        """
        partner = self._get(_id)
        wallets = partner.lcc_backend_ids
        if wallets:
            is_favorite = bool(wallets._filter_favorites())
        else:
            is_favorite = partner.is_favorite
        if is_favorite:
            return self.unset_favorite(_id)
        return self.set_favorite(_id)

    @restapi.method(
        [(["/is_transaction_allowed"], "GET")],
        input_param=Datamodel("partner.check.transaction.get.params"),
    )
    def is_transaction_allowed(self, partner_is_transaction_allowed_get_params):
        """Check that transaction is allowed between sender and recipient, based on wallet restriction rules."""
        Wallet = self.env["res.wallet"]
        sender_wallet = Wallet._get_sender_wallet(
            self.env.user.partner_id,
            wallet_ref=partner_is_transaction_allowed_get_params.sender_wallet_ident,
        )
        recipient_wallet = Wallet.get_by_name(
            partner_is_transaction_allowed_get_params.recipient_wallet_ident,
        )

        matched_wallet_restriction_rule = (
            sender_wallet.get_first_matching_restriction_rule()
        )
        if matched_wallet_restriction_rule:
            return matched_wallet_restriction_rule.recipient_is_allowed_by_rule(
                recipient_wallet,
            )

        # if no wallet restriction rule matches, all recipients are allowed
        return True

    ##########################################################
    # Private methods
    ##########################################################
    # The following method are 'private' and should be never never NEVER call
    # from the controller.

    def _get(self, _id):
        return self.env["res.partner"].sudo().browse(_id)

    def _build_search_recipients_domain(
        self,
        currency_uris,
        value="",
        website_url=None,
        extra_domain=None,
    ):
        """Build the recipient search domain.

        Applies value/website_url filters

        Args:
            extra_domain: additional Odoo domain clauses to inject
                into the search (e.g. status filters).
        """
        alt_currency_ids = self.env["res.alt.currency"].search(
            [("uri", "in", currency_uris)],
        )
        domain = [
            ("alt_currency_id", "in", alt_currency_ids.ids),
            ("partner_id.active", "=", True),
            ("partner_id.public_profile_id.name", "!=", False),  # only main profiles
        ]
        if extra_domain:
            domain += extra_domain

        if value:
            domain.extend(
                [
                    "|",
                    "|",
                    "|",
                    "|",
                    "|",
                    "|",
                    "|",
                    "|",
                    ("label", "ilike", value),
                    ("partner_id.public_profile_id.name", "ilike", value),
                    ("partner_id.public_profile_id.business_name", "ilike", value),
                    ("partner_id.public_profile_id.email", "ilike", value),
                    ("partner_id.public_profile_id.phone", "ilike", value),
                    ("partner_id.public_profile_id.mobile", "ilike", value),
                    ("partner_id.industry_id", "ilike", value),
                    ("partner_id.secondary_industry_ids.name", "ilike", value),
                    ("partner_id.keywords", "ilike", value),
                ],
            )
        if website_url:
            partner_id = website_url.split("-")[-1]
            try:
                partner_id = int(partner_id)
                domain.extend([("partner_id.id", "=", partner_id)])
            except ValueError:
                msg = "Url not valid."
                raise MissingError(msg)

        _logger.debug(f"DOMAIN: {domain}")
        return domain

    def _get_recipient_rule_domain(self, currency_uris, sender_wallet_ident=None):
        """Return the domain of recipients allowed to the sender wallet.

        The sender wallet is resolved like for a transaction check. Without
        sender wallet or matching restriction rule, every recipient is
        allowed and the domain is empty.

        Raises the errors of ``res.wallet._get_sender_wallet()`` when
        ``sender_wallet_ident`` does not designate a wallet of the user.
        """
        sender_wallet = self.env["res.wallet"].sudo()._get_sender_wallet(
            self.env.user.partner_id,
            wallet_ref=sender_wallet_ident,
            currency_uris=currency_uris,
        )
        if not sender_wallet:  # an empty recordset is falsy
            return []
        rule = sender_wallet.get_first_matching_restriction_rule()
        if not rule:
            return []
        return rule._get_recipient_domain()

    def _build_recipients_set(
            self,
            domain,
            value="",
            offset=0,
            limit=None,
            order="partner_public_name asc",
    ):
        """Return the matching wallets of one page of recipient partners.

        ``offset`` and ``limit`` count partners, not wallets: a page holds
        ``limit`` partners (fewer only on the last page), each with all of
        its wallets matching ``domain``. ``domain`` must already contain
        every condition, restriction rules included: nothing is removed
        after the page is cut.

        A favorite is a wallet marked by the current user. Without a
        search ``value``, only the favorite wallets are returned. With one,
        the partners having a favorite among their matching wallets come
        first, then the other partners; all the matching wallets of a
        partner are returned, its favorites first. Two searches fake this
        order. ``partner_id`` and ``id`` end the order so that pages are
        stable between requests, homonyms included.

        Returns a ``res.wallet`` recordset, partners in page order.
        """
        rpb = self.env["res.wallet"].sudo()
        # Without a usable order, keep the model's default order as before.
        order = f"{order or rpb._order}, partner_id, id"
        favorite = ("favorite_user_ids", "in", self.env.uid)
        end = None if limit is None else offset + limit

        favorites = rpb.search(expression.AND([[favorite], domain]), order=order)
        partner_ids = list(dict.fromkeys(favorites.partner_id.ids))
        wallets = favorites
        if value:
            others_domain = domain
            if end is not None and len(partner_ids) >= end:
                # The favorites fill the page: only their wallets are needed
                others_domain = expression.AND(
                    [[("partner_id", "in", partner_ids[offset:end])], domain]
                )
            others = rpb.search(others_domain, order=order) - favorites
            wallets += others
            partner_ids = list(dict.fromkeys(partner_ids + others.partner_id.ids))

        wallet_ids_by_partner = {}
        for wallet in wallets:
            wallet_ids_by_partner.setdefault(wallet.partner_id.id, []).append(wallet.id)
        recipients = rpb.browse(
            [
                wallet_id
                for partner_id in partner_ids[offset:end]
                for wallet_id in wallet_ids_by_partner[partner_id]
            ]
        )
        _logger.debug(f"recipients: {recipients}")
        return recipients

    def _search_recipients_common(
            self,
            backend_keys,
            value="",
            offset=0,
            limit=None,
            order="name asc",
            website_url=None,
            sender_wallet_ident=None,
            apply_restriction_rules=False,
            extra_domain=None,
    ):
        """Search recipients by profile or wallet name, email, phone or website_url.

        Resolves backend_keys to currencies, builds the search domain (with
        the sender wallet's restriction rule when ``apply_restriction_rules``),
        then returns one page of partners, each with its matched wallets.
        ``offset`` and ``limit`` count partners.
        """
        backend_keys = set(self.env.user.partner_id.backends()) & set(
            backend_keys,
        )
        # Transform backend_keys in backend_URI if needed
        # TO BE REMOVED once Monujo sends URIs through the API
        currency_uris = transform_backend_keys_in_currency_uris(backend_keys)

        domain = self._build_search_recipients_domain(
            currency_uris,
            value,
            website_url,
            extra_domain,
        )
        if apply_restriction_rules:
            domain = expression.AND([
                domain,
                self._get_recipient_rule_domain(currency_uris, sender_wallet_ident),
            ])
        offset = offset or 0
        limit = limit or None
        order = _recipient_order_normalize(order or "name asc")

        recipients = self._build_recipients_set(
            domain,
            value,
            offset,
            limit,
            order,
        )

        return self._get_recipient_rows(recipients, currency_uris)

    def _get_recipient_rows(self, wallets, currency_uris, partners=None):
        """Return one recipient row per partner, listing only ``wallets``.

        A row holds the public profile of a partner and, among its
        wallets, those given here: not its other wallets. Rows follow the
        order of ``partners`` when given, otherwise the order in which
        the partners first appear in ``wallets``. A partner without
        public profile gives no row.
        """
        if partners is None:
            partners = wallets.partner_id
        rows = []
        for partner in partners:
            profile = partner.lcc_profile_info()
            if not profile:
                continue
            listed = wallets.filtered(lambda w: w.partner_id == partner)
            row = profile[0]
            row["monujo_backends"] = listed._update_search_data(currency_uris)
            row["wallet_labels"] = listed._get_public_labels(currency_uris)
            # Favorites are set on wallets. Older apps only know
            # ``is_favorite``: the partner is one when a listed wallet is.
            row["wallet_favorites"] = listed._get_favorite_idents(currency_uris)
            row["is_favorite"] = bool(row["wallet_favorites"])
            rows.append(row)
        return {"count": len(rows), "rows": rows}

    def _prepare_params(self, params):
        for key in ["country", "state"]:
            if key in params:
                val = params.pop(key)
                if val.get("id"):
                    params[f"{key}_id"] = val["id"]
        return params

    def _get_credit_request_data(self, cr):
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        data = {
            "credit_id": cr.id,
            "order_id": cr.order_id.id if cr.order_id else 0,
            "order_url": base_url + cr.order_id.get_portal_url() if cr.order_id else "",
            "amount": cr.amount,
            "date": int(cr.create_date.timestamp()),
            "name": cr.partner_id.name,
            "monujo_backend": cr.wallet_id.get_wallet_data(),
            "paid": cr.state != "open",
            "state": cr.state,
            "wallet_label": cr.wallet_id.label or "",
            "wallet_uri": cr.wallet_id.uri,
        }

        if cr.requester_id:
            data["requester"] = {"name": cr.requester_id.name, "id": cr.requester_id.id}

        return data

    ##########################################################
    # Request Validators
    ##########################################################
    def _validator_create(self):
        return {
            "name": {"type": "string", "required": True, "empty": False},
            "street": {"type": "string", "nullable": True, "empty": True},
            "street2": {"type": "string", "nullable": True},
            "zip": {"type": "string", "nullable": True, "empty": True},
            "city": {"type": "string", "nullable": True, "empty": True},
            "phone": {"type": "string", "nullable": True, "empty": True},
            "mobile": {"type": "string", "nullable": True, "empty": True},
            "email": {"type": "string", "nullable": True, "empty": True},
            "state": {
                "type": "dict",
                "schema": {
                    "id": {"type": "integer", "coerce": to_int, "nullable": True},
                    "name": {"type": "string"},
                },
            },
            "country": {
                "type": "dict",
                "schema": {
                    "id": {
                        "type": "integer",
                        "coerce": to_int,
                        "required": True,
                        "nullable": False,
                    },
                    "name": {"type": "string"},
                },
            },
            "is_company": {"coerce": to_bool, "type": "boolean"},
            "is_favorite": {"coerce": to_bool, "type": "boolean"},
            "monujo_backends": {"type": "dict"},
        }

    def _validator_update(self):
        res = self._validator_create()
        for key in res:
            if "required" in res[key]:
                del res[key]["required"]
        return res

    def _validator_search(self):
        return {
            "value": {"type": "string", "nullable": False, "required": True},
            "backend_keys": {
                "type": "list",
                "nullable": True,
                "required": False,
                "empty": True,
                "schema": {"type": "string"},  # , "nullable": False, "required": False}
            },
        }

    def _validator_return_create(self):
        return self._validator_return_get()

    def _validator_return_update(self):
        return self._validator_return_get()

    def _validator_return_search(self):
        return self._validator_return_partners()

    def _validator_return_get(self):
        res = self._validator_create()
        _logger.debug(f"res: {res}")
        res.update({"id": {"type": "integer", "required": True, "empty": False}})
        return res

    def _validator_return_partners(self):
        return {
            "count": {"type": "integer", "required": True},
            "rows": {
                "type": "list",
                "required": True,
                "schema": {"type": "dict", "schema": self._validator_return_get()},
            },
        }

    def _validator_return_favorite(self):
        return self._validator_return_partners()

    def _validator_return_toggle_favorite(self):
        res = self._validator_create()
        res.update({"id": {"type": "integer", "required": True, "empty": False}})
        return res
