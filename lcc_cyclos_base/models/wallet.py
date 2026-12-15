import json
import logging
import secrets
import threading
from collections import defaultdict
from urllib.parse import urlencode

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.lcc_lokavaluto_app_connection import tools

from .cyclos_user_field import (
    ADDRESS_PREFIX,
    NEW_CYCLOS_ADDRESS,
    dump_cyclos_values,
    has_address,
    split_cyclos_values,
    watched_path,
)
from .res_partner import CYCLOS_LOGIN_PRINCIPAL_TYPE

_logger = logging.getLogger(__name__)

## Odoo route of the link e-mailed to set a new holder's Cyclos password.
PASSWORD_SETUP_ROUTE = "/cyclos/set-password"
PASSWORD_SETUP_TOKEN_BYTES = 32
## Internal name of the Cyclos channel of its web interface.
CYCLOS_WEB_CHANNEL = "main"
## Internal route of a Cyclos content page, followed by its internal name.
CYCLOS_CONTENT_PAGE_ROUTE = "page-content!page="
## Status of a Cyclos password the holder chose themselves.
CYCLOS_PASSWORD_CHOSEN_STATUS = "active"

## Fields the Cyclos user fields of a wallet depend on, besides those its
## currency's mapping reads (``cyclos_user_paths`` of the currencies).
CYCLOS_USER_VALUES_DEPENDS = (
    "type",
    "alt_currency_id",
    "cyclos_group_id",
    "alt_currency_id.cyclos_user_mapping_id",
    "alt_currency_id.cyclos_user_mapping_id.line_ids.sequence",
    "alt_currency_id.cyclos_user_mapping_id.line_ids.name",
    "alt_currency_id.cyclos_user_mapping_id.line_ids.value",
    "alt_currency_id.cyclos_user_mapping_id.line_ids.group_ids",
)
## Cyclos user fields of a currency without mapping.
NO_CYCLOS_USER_VALUES = dump_cyclos_values({})
## Scheduled action sending the Cyclos user fields that changed.
CYCLOS_USER_SYNC_CRON = "lcc_cyclos_base.ir_cron_cyclos_sync_user_fields"
## Wallets sent by one run of that action; it runs again for the others.
CYCLOS_USER_SYNC_BATCH = 50
## Key of the data kept until commit time, in ``cr.precommit.data``.
CYCLOS_USER_FIELDS_PRECOMMIT = "lcc_cyclos_base.cyclos_user_fields"
CYCLOS_USER_VALUES_GROUPS = (
    "lcc_lokavaluto_app_connection.group_wallet_accounts_manager,base.group_system"
)
## Outcomes of a failed sending of the Cyclos user fields.
CYCLOS_USER_SYNC_REFUSED = "refused"
CYCLOS_USER_SYNC_FAILED = "failed"


class ResPartnerBackend(models.Model):
    """Add backend commom property for local currency."""

    _inherit = "res.partner.backend"

    ## Raw answer of Cyclos to the wallet creation, kept for the wallet
    ## accounts managers who create and validate wallets: nothing reads it.
    cyclos_create_response = fields.Text(
        string="Cyclos create response",
        tracking=True,
        groups="lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
    )
    cyclos_id = fields.Char(string="Cyclos id", tracking=True)
    cyclos_login = fields.Char(
        string="Cyclos login",
        help="Login of the Cyclos user of this wallet, as Cyclos returned "
        "it at creation (Cyclos may generate it).",
        tracking=True,
    )
    cyclos_status = fields.Char(string="Cyclos Status", tracking=True)
    cyclos_group_id = fields.Many2one(
        "cyclos.group",
        string="Cyclos group",
        copy=False,
        tracking=True,
        help="Group of the Cyclos user of this wallet, as Odoo last read it: "
        "when it creates the user, and from Cyclos before sending the fields "
        "of the user.",
    )
    cyclos_initial_password = fields.Char(
        string="Cyclos temporary password",
        help="Password Odoo gave the Cyclos user at creation, kept until "
        "Cyclos reports that the holder chose their own.",
        groups="base.group_system",
        copy=False,
    )
    cyclos_password_setup_token = fields.Char(
        string="Cyclos password setup token",
        help="Secret part of the link of the last password setup e-mail.",
        groups="base.group_system",
        copy=False,
        index=True,
    )
    cyclos_password_pending = fields.Boolean(
        string="Cyclos password not chosen yet",
        help="The holder has not chosen their Cyclos password yet: Odoo "
        "still keeps the temporary password.",
        copy=False,
        tracking=True,
    )

    cyclos_user_values = fields.Text(
        string="Cyclos user fields",
        groups=CYCLOS_USER_VALUES_GROUPS,
        compute="_compute_cyclos_user_values",
        store=True,
        help="Fields of the Cyclos user computed by the mapping of the "
        "currency, as JSON.",
    )
    cyclos_user_values_error = fields.Text(
        string="Cyclos user fields error",
        groups=CYCLOS_USER_VALUES_GROUPS,
        compute="_compute_cyclos_user_values",
        store=True,
        help="Why the mapping of the currency could not compute the fields "
        "of the Cyclos user.",
    )
    cyclos_user_values_sent = fields.Text(
        string="Cyclos user fields sent",
        groups=CYCLOS_USER_VALUES_GROUPS,
        copy=False,
        help="Fields of the Cyclos user that Cyclos last accepted, as JSON.",
    )
    cyclos_user_values_refused = fields.Text(
        string="Cyclos user fields refused",
        groups=CYCLOS_USER_VALUES_GROUPS,
        copy=False,
        help="Fields of the Cyclos user that Cyclos last refused, as JSON: "
        "Odoo sends them again only from the Synchronize to Cyclos button.",
    )
    cyclos_user_sync_error = fields.Text(
        string="Cyclos user fields sending error",
        groups=CYCLOS_USER_VALUES_GROUPS,
        copy=False,
        help="Why Odoo could not send the fields of the Cyclos user.",
    )
    cyclos_user_sync_needed = fields.Boolean(
        string="Cyclos user fields to send",
        compute="_compute_cyclos_user_sync_needed",
        store=True,
        index=True,
        help="The computed fields of the Cyclos user changed since Cyclos "
        "last accepted or refused them: Odoo sends them shortly.",
    )

    def _cyclos_user_values_depends(self):
        """Return the dependencies of the Cyclos user fields of wallets.

        They include the fields that the mappings of the currencies read,
        stored in the database (``cyclos_user_paths``): the registry asks
        for them when it is set up.
        """
        cr = self.env.cr
        cr.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'res_alt_currency' "
            "AND column_name = 'cyclos_user_paths'"
        )
        if not cr.fetchone():
            return list(CYCLOS_USER_VALUES_DEPENDS)
        cr.execute(
            "SELECT cyclos_user_paths FROM res_alt_currency "
            "WHERE cyclos_user_paths IS NOT NULL"
        )
        depends = set()
        for (paths,) in cr.fetchall():
            for path in paths.split():
                try:
                    depend = watched_path(self.pool, self._name, path, check_leaf=False)
                except ValueError as e:
                    _logger.warning("Cyclos user fields: %s not watched: %s", path, e)
                    continue
                if depend:
                    depends.add(depend)
        return [*CYCLOS_USER_VALUES_DEPENDS, *sorted(depends)]

    def _cyclos_watch_user_values_depends(self):
        """Set up the registry again if the dependencies of the Cyclos user
        fields stored in the database differ from those it watches; the
        other Odoo processes reload theirs at their next request."""
        field = self._fields["cyclos_user_values"]
        if not self.pool.ready:
            ## The registry is being loaded: it is set up once loaded.
            return
        if tuple(self._cyclos_user_values_depends()) != self.pool.field_depends[field]:
            _logger.info("Cyclos user fields: watching the fields read again")
            self.pool.setup_models(self.env.cr)

    def _cyclos_user_fields_precommit_data(self):
        """Return the data gathered until commit time: the paths read by the
        mappings, by currency id (``paths``), the currencies whose mapping
        changed (``reset``), and whether wallets are to send (``trigger``)."""
        precommit = self.env.cr.precommit
        data = precommit.data.get(CYCLOS_USER_FIELDS_PRECOMMIT)
        if data is None:
            data = precommit.data[CYCLOS_USER_FIELDS_PRECOMMIT] = {
                "paths": defaultdict(set),
                "reset": set(),
                "trigger": False,
            }
            precommit.add(self.sudo()._cyclos_user_fields_precommit)
        return data

    def _cyclos_user_fields_precommit(self):
        """When the transaction is flushed, watch the fields the mappings
        read and wake the sending of the Cyclos user fields up.

        Odoo flushes before committing, but also in the middle of a
        transaction: while it installs or updates the module, before its
        scheduled action is loaded, which then has nothing to send.
        """
        data = self.env.cr.precommit.data.pop(CYCLOS_USER_FIELDS_PRECOMMIT)
        self.env["res.alt.currency"]._cyclos_watch_paths(data["paths"], data["reset"])
        cron = self.env.ref(CYCLOS_USER_SYNC_CRON, raise_if_not_found=False)
        if data["trigger"] and cron:
            cron._trigger()

    @api.depends(lambda self: self._cyclos_user_values_depends())
    def _compute_cyclos_user_values(self):
        """Compute the Cyclos user fields; a failing mapping gives an error
        instead, so that it never prevents saving what it reads."""
        collected = self._cyclos_user_fields_precommit_data()["paths"]
        for wallet in self:
            currency = wallet.alt_currency_id
            values = error = False
            if wallet.type == "cyclos" and currency:
                ## Wallets being edited in a form are not saved: what they
                ## read needs no watching.
                paths = collected[currency.id] if isinstance(currency.id, int) else set()
                try:
                    values = dump_cyclos_values(currency._cyclos_user_values(wallet, paths))
                except UserError as e:
                    error = str(e)
            wallet.cyclos_user_values = values
            wallet.cyclos_user_values_error = error

    @api.depends(
        "cyclos_id",
        "cyclos_user_values",
        "cyclos_user_values_sent",
        "cyclos_user_values_refused",
    )
    def _compute_cyclos_user_sync_needed(self):
        for wallet in self:
            values = wallet.cyclos_user_values
            wallet.cyclos_user_sync_needed = bool(
                wallet.cyclos_id
                and values
                and values != NO_CYCLOS_USER_VALUES
                and values
                not in (wallet.cyclos_user_values_sent, wallet.cyclos_user_values_refused)
            )
        if any(self.mapped("cyclos_user_sync_needed")):
            self._cyclos_user_fields_precommit_data()["trigger"] = True

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("cyclos_id"):
                vals["ident"] = vals.get("cyclos_id")
        return super(ResPartnerBackend, self).create(vals_list)

    def write(self, vals):
        if vals.get("cyclos_id"):
            vals["ident"] = vals.get("cyclos_id")
        return super(ResPartnerBackend, self).write(vals)

    def get_wallet_json_data(self):
        """Returns normalized wallet data in JSON

        By default, and if no wallet in self, only return alt_currency json data.
        Need to be overrided by financial backend add-ons.

        """

        data = super().get_wallet_json_data()
        if self.cyclos_id:
            data["accounts"].append(
                {
                    "owner_id": self.cyclos_id,
                    "url": self.alt_currency_id.cyclos_server_url,
                    "active": self.status == "active",
                    "is_topup_allowed": self.is_topup_allowed,
                    "is_payment_request_allowed": self.is_payment_request_allowed,
                },
            )

        ## Whoever may reconvert is given the safe wallet's public name and
        ## address: they are read as superuser, members cannot read them.
        safe_wallet_partner = self.alt_currency_id.sudo().cyclos_debit_wallet_partner

        if safe_wallet_partner and self.is_reconversion_allowed:
            safe_wallet_profile_info = safe_wallet_partner.lcc_profile_info()
            if safe_wallet_profile_info:
                if len(safe_wallet_profile_info) > 1:
                    msg = "Safe partner has more than one public profile"
                    raise ValueError(msg)

                ## Safe wallet is configured and has a public profile
                data["safe_wallet_recipient"] = safe_wallet_profile_info[0]

                monujo_backends = (
                    safe_wallet_partner.lcc_backend_ids._update_search_data(
                        [self.alt_currency_id.uri],
                    )
                )
                if len(monujo_backends) > 1:
                    msg = "Safe partner has more than one wallet"
                    raise ValueError(msg)
                data["safe_wallet_recipient"]["monujo_backends"] = monujo_backends

            else:
                _logger.error(
                    "Safe wallet %s has no public profile",
                    safe_wallet_partner.name,
                )
        return data

    @api.depends("name", "type", "cyclos_status")
    def _compute_status(self) -> None:
        super()._compute_status()
        for rec in self:
            if rec.type == "cyclos":
                if rec.cyclos_status == "active":
                    rec.status = "active"
                elif rec.cyclos_status == "blocked":
                    rec.status = "blocked"
                elif rec.cyclos_status == "disabled":
                    rec.status = "inactive"
                elif rec.cyclos_status == "pending":
                    rec.status = "to_confirm"
                else:
                    rec.status = ""

    def _check_cyclos_wallet_write_access(self) -> None:
        """Check the user may write on the wallets.

        The wallet form buttons call Cyclos as its administrator, or
        e-mail the holder, before writing on the wallet or without
        writing on it: the write access check of a write would come too
        late, once Cyclos is already changed or the e-mail sent.
        """
        self.check_access_rights("write")
        self.check_access_rule("write")

    def cyclos_validate_user(self) -> None:
        self._check_cyclos_wallet_write_access()
        for record in self:
            if record.cyclos_status == "pending":
                res = record.alt_currency_id._cyclos_rest_call(
                    "POST",
                    f"/{record.cyclos_id}/registration/validate",
                )
                _logger.debug(f"res: {res.text}")
                data = json.loads(res.text)
                if data.get("status", False) and data.get("status") == "active":
                    record.write(
                        {
                            "cyclos_status": data.get("status", ""),
                            "cyclos_create_response": res.text,
                        },
                    )

    def cyclos_activate_user(self) -> None:
        self._check_cyclos_wallet_write_access()
        for record in self:
            if record.cyclos_status != "active":
                data = {"status": "active", "comment": "Activated by Odoo"}
                record.alt_currency_id._cyclos_rest_call(
                    "POST",
                    f"/{record.cyclos_id}/status",
                    data=data,
                )
                res = record.alt_currency_id._cyclos_rest_call(
                    "GET",
                    f"/{record.cyclos_id}/status",
                )
                _logger.debug(f"res: {res}")
                data_res = json.loads(res.text)
                record.write(
                    {
                        "cyclos_status": data_res.get("status", ""),
                    },
                )

    def cyclos_block_user(self) -> None:
        self._check_cyclos_wallet_write_access()
        for record in self:
            if record.cyclos_status != "blocked":
                data = {"status": "blocked", "comment": "Blocked by Odoo"}
                record.alt_currency_id._cyclos_rest_call(
                    "POST",
                    f"/{record.cyclos_id}/status",
                    data=data,
                )
                res = record.alt_currency_id._cyclos_rest_call(
                    "GET",
                    f"/{record.cyclos_id}/status",
                )
                _logger.debug(f"res: {res}")
                data_res = json.loads(res.text)
                record.write(
                    {
                        "cyclos_status": data_res.get("status", ""),
                    },
                )

    def cyclos_disable_user(self) -> None:
        self._check_cyclos_wallet_write_access()
        for record in self:
            if record.cyclos_status != "disabled":
                data = {"status": "disabled", "comment": "Disabled by Odoo"}
                record.alt_currency_id._cyclos_rest_call(
                    "POST",
                    f"/{record.cyclos_id}/status",
                    data=data,
                )
                res = record.alt_currency_id._cyclos_rest_call(
                    "GET",
                    f"/{record.cyclos_id}/status",
                )
                _logger.debug(f"res: {res}")
                data_res = json.loads(res.text)
                record.write(
                    {
                        "cyclos_status": data_res.get("status", ""),
                    },
                )

    def cyclos_send_password_setup_email(self) -> None:
        """E-mail the holder a new link to choose their Cyclos password.

        The link replaces the one of any previous e-mail.
        """
        self._check_cyclos_wallet_write_access()
        template = self.env.ref("lcc_cyclos_base.mail_template_cyclos_password_setup")
        for record in self:
            if not record.cyclos_password_pending:
                raise UserError(
                    _("The holder of %s already chose their Cyclos password.")
                    % record.display_name
                )
            missing = [
                label
                for label, value in (
                    (_("Cyclos login"), record.cyclos_login),
                    (_("holder e-mail"), record.partner_id.email),
                    (
                        _("Cyclos web address"),
                        record.alt_currency_id.cyclos_web_url,
                    ),
                )
                if not value
            ]
            if missing:
                raise UserError(
                    _("Cannot send the password setup e-mail of %s: missing %s.")
                    % (record.display_name, ", ".join(missing))
                )
            token = secrets.token_urlsafe(PASSWORD_SETUP_TOKEN_BYTES)
            record.sudo().cyclos_password_setup_token = token
            link = f"{record.get_base_url()}{PASSWORD_SETUP_ROUTE}/{token}"
            template.with_context(cyclos_password_setup_link=link).send_mail(
                record.id
            )

    @api.model
    def _cyclos_wallet_by_setup_token(self, token):
        """Return the wallet whose password setup link carries ``token``."""
        if not token:
            return self.browse()
        wallets = self.sudo().search(
            [("type", "=", "cyclos"), ("cyclos_password_setup_token", "=", token)]
        )
        if len(wallets) > 1:
            raise UserError(_("Several wallets share a password setup link."))
        return wallets

    def _cyclos_password_setup_redirect(self) -> str:
        """Return where the password setup link sends the holder.

        While the holder has not chosen their password: the Cyclos web
        interface, with a session Odoo opens with the temporary password,
        where Cyclos asks for the new one, then shows the currency's
        return page if set. Afterwards: the Cyclos web interface, at its
        login page.
        """
        self.ensure_one()
        web_url = self.alt_currency_id.cyclos_web_url.rstrip("/")
        if not self.cyclos_password_pending or self._cyclos_check_password_chosen():
            return f"{web_url}/"
        password = self.sudo().cyclos_initial_password
        if not password:
            raise UserError(
                _("Odoo no longer has the temporary Cyclos password of %s.")
                % self.display_name
            )
        res = self.alt_currency_id._cyclos_rest_call(
            "POST",
            "/auth/session",
            api_login=self.cyclos_login,
            api_password=password,
            headers={
                "Channel": CYCLOS_WEB_CHANNEL,
                "Principal-Type": CYCLOS_LOGIN_PRINCIPAL_TYPE,
            },
        )
        query = {"sessionToken": json.loads(res.text)["sessionToken"]}
        return_page = self.alt_currency_id.cyclos_password_setup_return_page
        if return_page:
            ## Cyclos opens this internal page once the password is chosen.
            query["returnTo"] = f"{CYCLOS_CONTENT_PAGE_ROUTE}{return_page}"
        return f"{web_url}/?{urlencode(query)}"

    def _cyclos_check_password_chosen(self) -> bool:
        """Forget the temporary password if Cyclos reports the holder's own.

        Return whether the holder chose their password. Errors reaching
        Cyclos are raised: the temporary password is then kept.
        """
        self.ensure_one()
        res = self.alt_currency_id._cyclos_rest_call(
            "GET",
            f"/{self.cyclos_id}/passwords/{self.alt_currency_id.cyclos_password_type}",
        )
        if json.loads(res.text)["status"] != CYCLOS_PASSWORD_CHOSEN_STATUS:
            return False
        self.sudo().write(
            {"cyclos_initial_password": False, "cyclos_password_pending": False}
        )
        return True

    @api.model
    def _cron_cyclos_check_password_setup(self) -> None:
        """Forget the temporary passwords that holders have replaced."""
        for wallet in self.sudo().search(
            [("type", "=", "cyclos"), ("cyclos_password_pending", "=", True)]
        ):
            try:
                wallet._cyclos_check_password_chosen()
            except Exception:
                _logger.exception(
                    "Could not check the Cyclos password of wallet %s: "
                    "its temporary password is kept.",
                    wallet.id,
                )

    def cyclos_sync_user_fields(self) -> None:
        """Read the group of each Cyclos user, then send to Cyclos the fields
        of the user computed by the mapping of the currency; the fields not
        mapped keep their Cyclos value."""
        ## Before reading the group: that already calls Cyclos as its
        ## administrator.
        self._check_cyclos_wallet_write_access()
        self._cyclos_read_group()
        self._cyclos_send_user_fields()

    def _cyclos_read_group(self) -> None:
        """Record the group that Cyclos gives the user of each wallet: an
        administrator of Cyclos may have moved the user since Odoo last
        read it."""
        for wallet in self:
            currency = wallet.alt_currency_id
            membership = json.loads(
                currency._cyclos_rest_call("GET", f"/{wallet.cyclos_id}/group").text
            )
            group = currency._cyclos_group(membership["group"])
            if wallet.cyclos_group_id != group:
                wallet.cyclos_group_id = group

    def _cyclos_send_user_fields(self) -> None:
        """Send to Cyclos the fields of its user computed by the mapping of
        the currency; the fields not mapped keep their Cyclos value."""
        self._check_cyclos_wallet_write_access()
        for record in self:
            currency = record.alt_currency_id
            holder = record.partner_id.display_name
            values = currency._cyclos_user_values(record)
            user_values, address_values = split_cyclos_values(values)
            res = currency._cyclos_rest_call(
                "GET", f"/users/{record.cyclos_id}/data-for-edit"
            )
            edit_data = json.loads(res.text)
            address_request = record._cyclos_address_request(address_values)
            address_configuration = address_request and address_request[3]
            ## Everything is checked before anything is sent.
            currency._cyclos_check_editable(
                values, edit_data["profileFieldActions"], holder, address_configuration
            )
            required = currency._cyclos_required_fields(edit_data, address_configuration)
            currency._cyclos_check_required(
                values,
                required,
                holder,
                record.cyclos_group_id,
                ## A new address has no value yet for the fields not mapped.
                complete={name for name in required if name.startswith(ADDRESS_PREFIX)}
                if address_request and address_request[0] == "POST"
                else (),
            )
            if user_values:
                currency._cyclos_rest_call(
                    "PUT",
                    f"/users/{record.cyclos_id}",
                    data=currency._cyclos_user_payload(values, edit_data["user"]),
                )
            if address_request:
                method, entrypoint, address, _configuration = address_request
                currency._cyclos_rest_call(method, entrypoint, data=address)
            record.write(
                {
                    "cyclos_user_values_sent": dump_cyclos_values(values),
                    "cyclos_user_values_refused": False,
                    "cyclos_user_sync_error": False,
                }
            )

    def _cyclos_address_request(self, address_values):
        """Return how to send the address fields ``address_values`` of the
        Cyclos user of the wallet: ``(method, entrypoint, address,
        configuration)``, where ``configuration`` is the address
        configuration of Cyclos for this user (``enabledFields``...).

        Odoo updates the default address of the user, keeping its fields
        that are not mapped; it creates one, hidden, when the user has no
        address and the fields describe one (a label or a position alone do
        not). ``None`` when there is nothing to send.
        """
        self.ensure_one()
        if not address_values:
            return None
        currency = self.alt_currency_id
        holder = self.partner_id.display_name
        listing = json.loads(
            currency._cyclos_rest_call(
                "GET", f"/{self.cyclos_id}/addresses/list-data"
            ).text
        )
        addresses = listing.get("addresses") or []
        defaults = [address for address in addresses if address.get("defaultAddress")]
        if addresses and len(defaults) != 1:
            raise UserError(
                _(
                    "Cyclos gives the user of %(holder)s %(count)s default "
                    "addresses: Odoo cannot tell which address to update."
                )
                % {"holder": holder, "count": len(defaults)}
            )
        if defaults:
            address_id = defaults[0]["id"]
            data = json.loads(
                currency._cyclos_rest_call(
                    "GET", f"/addresses/{address_id}/data-for-edit"
                ).text
            )
            if not data.get("canEdit"):
                raise UserError(
                    _("Cyclos does not let Odoo change the address of %s.") % holder
                )
            return (
                "PUT",
                f"/addresses/{address_id}",
                currency._cyclos_address_payload(address_values, data["address"], holder),
                data,
            )
        if not has_address(address_values):
            return None
        if not listing.get("canCreate"):
            raise UserError(
                _("Cyclos does not let Odoo give an address to the user of %s.") % holder
            )
        data = json.loads(
            currency._cyclos_rest_call(
                "GET", f"/{self.cyclos_id}/addresses/data-for-new"
            ).text
        )
        return (
            "POST",
            f"/{self.cyclos_id}/addresses",
            currency._cyclos_address_payload(
                address_values, {**(data.get("address") or {}), **NEW_CYCLOS_ADDRESS}, holder
            ),
            data,
        )

    def _cyclos_sync_user_fields_recording_errors(self):
        """Send the Cyclos user fields, recording a failure on the wallet.

        Return ``None`` when Cyclos accepted them; otherwise
        ``CYCLOS_USER_SYNC_REFUSED`` when Odoo or Cyclos refused these values
        (they are not sent again until they change), or
        ``CYCLOS_USER_SYNC_FAILED`` when sending failed otherwise, Cyclos
        being unreachable for instance (they stay to send).
        """
        self.ensure_one()
        ## The group read is kept even when Cyclos refuses the values.
        try:
            with self.env.cr.savepoint():
                self._cyclos_read_group()
        except Exception as e:
            return self._cyclos_record_sync_error(
                e, CYCLOS_USER_SYNC_FAILED, self.cyclos_user_values_refused
            )
        values = self.cyclos_user_values
        try:
            with self.env.cr.savepoint():
                self._cyclos_send_user_fields()
        except (UserError, ValueError) as e:
            return self._cyclos_record_sync_error(e, CYCLOS_USER_SYNC_REFUSED, values)
        except Exception as e:
            return self._cyclos_record_sync_error(
                e, CYCLOS_USER_SYNC_FAILED, self.cyclos_user_values_refused
            )
        return None

    def _cyclos_record_sync_error(self, error, outcome, refused):
        """Record on the wallet that sending its Cyclos user fields failed
        with ``error``, ``refused`` being the values refused; return
        ``outcome``."""
        _logger.warning("Cyclos user fields of %s not sent: %s", self, error)
        if str(error) != self.cyclos_user_sync_error:
            self.message_post(
                body=_("The Cyclos user fields could not be sent: %s") % error
            )
        vals = {
            "cyclos_user_sync_error": str(error),
            "cyclos_user_values_refused": refused,
        }
        ## Writing unchanged values would only conflict with concurrent
        ## changes of the wallet.
        vals = {name: value for name, value in vals.items() if self[name] != value}
        if vals:
            self.write(vals)
        return outcome

    @api.model
    def _cron_cyclos_sync_user_fields(self):
        """Send the Cyclos user fields that changed, committing after each
        wallet; run again at once while wallets remain, unless sending
        failed for a reason other than a refusal."""
        wallets = self.search(
            [("cyclos_user_sync_needed", "=", True)],
            order="id",
            limit=CYCLOS_USER_SYNC_BATCH + 1,
        )
        failed = False
        for wallet in wallets[:CYCLOS_USER_SYNC_BATCH]:
            outcome = wallet._cyclos_sync_user_fields_recording_errors()
            failed = failed or outcome == CYCLOS_USER_SYNC_FAILED
            if not getattr(threading.current_thread(), "testing", False):
                self.env.cr.commit()
        if len(wallets) > CYCLOS_USER_SYNC_BATCH and not failed:
            self.env.ref(CYCLOS_USER_SYNC_CRON)._trigger()

    def _force_cyclos_password(self, password) -> None:
        for record in self:
            data = {
                "newPassword": password,
                "checkConfirmation": True,
                "newPasswordConfirmation": password,
                "forceChange": False,
            }
            try:
                record.alt_currency_id._cyclos_rest_call(
                    "POST",
                    "/{}/passwords/{}/change".format(
                        record.cyclos_id,
                        record.alt_currency_id.cyclos_password_type,
                    ),
                    data=data,
                )
            except ValueError as e:
                if (
                    len(e.args) > 1
                    and e.args[1].status_code == 422
                    and "newPassword" in e.args[1].json().get("properties", [])
                ):
                    _logger.debug("Ignoring Cyclos NewPassword Error !")
                else:
                    raise
            except requests.exceptions.HTTPError as e:
                if (
                    e.response.status_code == 409
                    and e.response.json().get("code") == "staleEntity"
                ):
                    _logger.debug(
                        "Ignoring Cyclos staleEntity on password change "
                        "(concurrent request already applied it)"
                    )
                else:
                    raise

    def _cyclos_create_user_token(self, api_login, api_password):
        self.ensure_one()
        for record in self:
            res = record.alt_currency_id._cyclos_rest_call(
                "POST",
                "/auth/session",
                data={"timeoutInSeconds": 90000},
                api_login=api_login,
                api_password=api_password,
            )
            _logger.debug(f"res TOKEN: {res.text}")
            data = json.loads(res.text)
            return data.get("sessionToken", False)
        return None

    def _cyclos_remove_user_token(self, api_login, api_password) -> None:
        for record in self:
            res = record.alt_currency_id._cyclos_rest_call(
                "DELETE",
                "/auth/session",
                api_login=api_login,
                api_password=api_password,
            )
            _logger.debug(f"res: {res.text}")

    def _credit_wallet(self, amount=0):
        """Send credit request to the financial backend."""
        self.ensure_one()
        res = super()._credit_wallet(amount)
        if self.type != "cyclos":
            return res

        data = {
            "amount": amount,
            "description": f"Credited by {self.alt_currency_id.name}",
            "subject": self.cyclos_id,
            "type": (
                self.alt_currency_id.cyclos_credit_payment_type_pro
                if self.partner_id.is_company
                else self.alt_currency_id.cyclos_credit_payment_type_user
            ),
        }
        _logger.debug(f"data: {data}")
        response = self.alt_currency_id._cyclos_rest_call(
            "POST",
            "/system/payments",
            data=data,
        )
        _logger.debug(f"response: {response}")
        # TODO: need to check response
        return {"success": True, "response": response}

    def get_wallet_data(self):
        self.ensure_one()
        data = super().get_wallet_data()
        if self.type == "cyclos":
            data = [
                "cyclos:cyclos",
                self.cyclos_id,
            ]
        return data

    def _get_wallet_balance(self):
        self.ensure_one()
        res = super()._get_wallet_balance()
        if self.type != "cyclos":
            return res
        try:
            res = self.alt_currency_id._cyclos_rest_call(
                "GET", f"/{self.cyclos_id}/accounts"
            )
            _logger.debug(f"res: {res}")
        except Exception as e:
            _logger.exception(tools.format_last_exception())
            return {
                "success": False,
                "response": "",
                "error_message": f"Failed to get wallet balance: {e}",
            }

        data_res = json.loads(res.text)
        balance = float(data_res[0].get("status", {}).get("balance", ""))

        return {"success": True, "response": balance}
