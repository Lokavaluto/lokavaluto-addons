import logging
from urllib.parse import unquote

from odoo.exceptions import AccessDenied, MissingError, ValidationError

from odoo.addons.component.core import Component
from odoo.addons.base_rest_datamodel.restapi import Datamodel

from . import features, lcc_api
from .gate import ANY_ADMIN_ACTION, SELF, WALLET_ADMIN

_logger = logging.getLogger(__name__)


class WalletService(Component):
    _inherit = "lcc.api.service"
    _name = "wallet.service"
    _usage = "wallet"
    _description = """Wallet Service — wallet management operations."""

    def _resolve_target_wallet(self, wallet_ident):
        """Resolve a non-archived wallet by ident on the caller's currency.

        Finds any wallet with ``active=True`` regardless of its
        backend-specific status (e.g. comchain ``disabled``).

        Args:
            wallet_ident: URL-decoded wallet identifier.

        Returns:
            Single ``res.wallet`` record.

        Raises:
            odoo.exceptions.MissingError: if no non-archived wallet
                matches the ident on the currency.
        """
        currency = self._get_caller_currency()
        target = self.env["res.wallet"].search(
            [
                ("alt_currency_id", "=", currency.id),
                ("active", "=", True),
                ("ident", "=", wallet_ident),
            ]
        )
        if not target:
            raise MissingError(
                f"Wallet '{wallet_ident}' not found on currency '{currency.ident}'"
            )
        return target

    def _update_wallet(self, wallet, vals):
        """Update a wallet record with the given values.

        Override in backend add-ons to validate, permission-check,
        and apply backend-specific fields.  Base is a no-op.

        Args:
            wallet: single ``res.wallet`` record.
            vals: dict of API-level field values from the request body.
        """

    def _archive_wallet(self, wallet):
        """Archive a wallet record.

        Sets ``active = False`` on the wallet.  Override in backend
        add-ons to also set backend-specific status fields before
        calling ``super()``.

        Args:
            wallet: single ``res.wallet`` record.
        """
        wallet.sudo().active = False

    def _set_favorite(self, wallet_ident, is_favorite):
        """Set, unset or (``None``) toggle a wallet as favorite of the user."""
        target = self._resolve_target_wallet(unquote(wallet_ident))
        if is_favorite is None:
            is_favorite = not target._filter_favorites()
        target._set_favorite(is_favorite)
        return {"is_favorite": is_favorite}

    def _get_wallet(self, wallet):
        """Return wallet account data from a resolved wallet record.

        Fetches JSON data via ``get_wallet_json_data()`` and extracts
        the single account entry.  Override in backend add-ons to add
        permission checks before calling ``super()``.

        Args:
            wallet: single ``res.wallet`` record.

        Returns:
            dict with the single account data.

        Raises:
            odoo.exceptions.MissingError: if accounts data is missing
                or has an unexpected number of entries.
        """
        data = wallet.get_wallet_json_data()
        if "accounts" not in data:
            raise MissingError("Wallet data should contain an 'accounts' field")
        if len(data["accounts"]) == 0:
            raise MissingError("Wallet has no account data")
        if len(data["accounts"]) > 1:
            raise MissingError(
                "Wallet has more than one account data, which is not supported"
            )
        return data["accounts"][0]

    def _contact_info(self, wallet):
        """Return contact info for the issuer and user of a wallet."""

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

        ## XXXvlab: it should be the company_id of the alt_currency_id
        company_id = self.env.user.company_id
        ## The endpoint's gate decides who gets this: read the owner as
        ## superuser, wallet admins may be portal users.
        return {
            "issuer": contact_info(company_id),
            "user": contact_info(wallet.sudo().partner_id),
        }

    # -- Endpoints --

    @lcc_api(
        [(["/<wallet_ident>/get"], "GET")],
        require_actions=SELF | WALLET_ADMIN,
    )
    @features("wallet/0")
    def get(self, wallet_ident):
        """Return wallet JSON data for a target wallet."""
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        return self._get_wallet(target)

    @lcc_api(
        [(["/<wallet_ident>/archive"], "POST")],
    )
    @features("wallet/0")
    def archive(self, wallet_ident):
        """Archive a wallet on the caller's currency."""
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        self._archive_wallet(target)
        return True

    @lcc_api(
        [(["/archived"], "GET")],
        require_actions=ANY_ADMIN_ACTION,
    )
    @features("wallet/0")
    def archived(self):
        """Return list of archived wallet idents on the caller's currency."""
        currency = self._get_caller_currency()
        wallets = (
            self.env["res.wallet"]
            .sudo()
            .with_context(active_test=False)
            .search(
                [
                    ("alt_currency_id", "=", currency.id),
                    ("active", "=", False),
                ]
            )
        )
        return list({w.ident for w in wallets if w.ident})

    @lcc_api(
        [(["/<wallet_ident>/update"], "POST")],
        input_param=Datamodel("wallet.update"),
    )
    @features("wallet/0")
    def update(self, wallet_ident, params):
        """Update a wallet on the caller's currency."""
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        self._update_wallet(target, params.data)
        return True

    @lcc_api(
        [(["/<wallet_ident>/label"], "POST")],
        input_param=Datamodel("wallet.label"),
        require_actions=SELF | WALLET_ADMIN,
    )
    @features("wallet/0")
    def set_label(self, wallet_ident, params):
        """Set the name of a wallet; a name is required.

        The name rules are checked by the wallet model, against the owner's
        wallets, also when an administrator renames someone else's wallet.
        """
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        label = self.env["res.wallet"]._normalize_label(params.label)
        if not label:
            raise ValidationError("[label-required] A wallet name is required.")
        target.sudo().label = label
        return {"label": target.label or ""}

    @lcc_api([(["/<wallet_ident>/favorite/set"], "POST")])
    @features("wallet/0")
    def set_favorite(self, wallet_ident):
        """Add a wallet to the favorite recipients of the caller.

        A favorite is one wallet, not all the wallets of its owner, and it
        belongs to the user, whatever wallet the user pays from.
        """
        return self._set_favorite(wallet_ident, True)

    @lcc_api([(["/<wallet_ident>/favorite/unset"], "POST")])
    @features("wallet/0")
    def unset_favorite(self, wallet_ident):
        """Remove a wallet from the favorite recipients of the caller."""
        return self._set_favorite(wallet_ident, False)

    @lcc_api([(["/<wallet_ident>/favorite/toggle"], "POST")])
    @features("wallet/0")
    def toggle_favorite(self, wallet_ident):
        """Add or remove a wallet from the favorite recipients of the caller."""
        return self._set_favorite(wallet_ident, None)

    @lcc_api(
        [(["/<wallet_ident>/contact-info"], "GET")],
        require_actions=SELF | WALLET_ADMIN,
    )
    @features("wallet/0")
    def contact_info(self, wallet_ident):
        """Report contact info for the issuer and user of a wallet."""
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        return self._contact_info(target)

    @lcc_api(
        [(["/<wallet_ident>/authorized-actions"], "GET")],
        require_actions=SELF | WALLET_ADMIN,
    )
    @features("wallet/0")
    def authorized_actions(self, wallet_ident):
        """Report authorized actions for a target wallet.

        Returns the coarse-grained actions the *target* wallet is
        allowed to perform (e.g. ``reconvert``, ``activate``,
        ``validate-credit-request``).
        """
        wallet_ident = unquote(wallet_ident)
        target = self._resolve_target_wallet(wallet_ident)
        ## Past the gate: the owner's rights are read as superuser, wallet
        ## admins may be portal users.
        return target.sudo().get_authorized_actions()

    @lcc_api(
        [(["/pending"], "GET")], require_actions="activate",
        input_param=Datamodel("account.search.info"),
    )
    @features("wallet/0")
    def pending(self, params):
        """List the wallets waiting for validation in the caller's currency."""
        currency = self._get_caller_currency()
        return self.work.component(usage="partner")._pending_wallets([currency.uri], params)

    @lcc_api([(["/<wallet_ident>/discard"], "POST")], require_actions="activate")
    @features("wallet/0")
    def discard(self, wallet_ident):
        """Refuse a wallet waiting for validation: it is archived."""
        target = self._resolve_target_wallet(unquote(wallet_ident))
        if target.status != "to_confirm":
            raise AccessDenied("Only pending wallets can be discarded.")
        self._archive_wallet(target)
        return True
