import json
import math
import logging
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_round

from odoo.addons.lcc_lokavaluto_app_connection import tools

from .cyclos_user_field import (
    ADDRESS_CONFIGURABLE_FIELDS,
    ADDRESS_LOCATION_FIELDS,
    ADDRESS_PREFIX,
    CYCLOS_BASIC_USER_FIELDS,
    NEW_CYCLOS_ADDRESS,
    dump_cyclos_values,
    has_address,
    split_cyclos_values,
    to_cyclos_text,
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
    "cyclos_id",
    "active",
    "alt_currency_id.cyclos_sync_plan_ids.automatic",
    "alt_currency_id.cyclos_sync_plan_ids.wallet_domain",
    "alt_currency_id.cyclos_sync_plan_ids.sequence",
    "alt_currency_id.cyclos_sync_plan_ids.mapping_id.line_ids.sequence",
    "alt_currency_id.cyclos_sync_plan_ids.mapping_id.line_ids.name",
    "alt_currency_id.cyclos_sync_plan_ids.mapping_id.line_ids.value",
    "alt_currency_id.cyclos_sync_plan_ids.mapping_id.line_ids.group_ids",
)
## Cyclos user fields of a currency without mapping.
NO_CYCLOS_USER_VALUES = dump_cyclos_values({})
## Scheduled action sending the Cyclos user fields that changed.
CYCLOS_USER_SYNC_CRON = "lcc_cyclos_base.ir_cron_cyclos_sync_user_fields"
## Wallets sent by one run of that action; it runs again for the others.
CYCLOS_USER_SYNC_BATCH = 50
CYCLOS_USER_SYNC_TIMEOUT = 30
## Key of the data kept until commit time, in ``cr.precommit.data``.
CYCLOS_USER_FIELDS_PRECOMMIT = "lcc_cyclos_base.cyclos_user_fields"
CYCLOS_USER_VALUES_GROUPS = (
    "lcc_lokavaluto_app_connection.group_wallet_accounts_manager,base.group_system"
)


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
        "Odoo does not automatically retry them until the values change.",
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
                    values = dump_cyclos_values(wallet._cyclos_desired_values(paths)[0])
                except UserError as e:
                    error = str(e)
            wallet.cyclos_user_values = values
            wallet.cyclos_user_values_error = error

    def _cyclos_running_plans(self, paths=None):
        self.ensure_one()
        wallet = self.sudo()
        plans = wallet.alt_currency_id.cyclos_sync_plan_ids.filtered("automatic").sorted(
            lambda plan: (plan.sequence, plan.id)
        )
        if paths is not None:
            for plan in plans:
                paths.update(plan._domain_paths())
        if not (wallet.type == "cyclos" and wallet.cyclos_id and isinstance(wallet.id, int)):
            return plans.browse()
        return plans.filtered(lambda plan: wallet.filtered_domain(plan._scope()))

    def _cyclos_desired_values(self, paths=None):
        """Return the automatic export values and their winning source plans."""
        paths = set() if paths is None else paths
        values, sources = {}, {}
        for plan in self._cyclos_running_plans(paths):
            mapped = plan.mapping_id._cyclos_user_values(self.sudo(), paths)
            values.update(mapped)
            sources.update(dict.fromkeys(mapped, plan))
        return values, sources

    @api.depends(
        "cyclos_id",
        "cyclos_user_values",
        "cyclos_user_values_sent",
        "cyclos_user_values_refused",
    )
    def _compute_cyclos_user_sync_needed(self):
        for wallet in self:
            values = json.loads(wallet.cyclos_user_values or "{}")
            sent = json.loads(wallet.cyclos_user_values_sent or "{}")
            wallet.cyclos_user_sync_needed = bool(
                wallet.cyclos_id
                and values
                and any(sent.get(name) != value for name, value in values.items())
                and values != json.loads(wallet.cyclos_user_values_refused or "{}")
            )
        if not self.env.context.get("cyclos_sync_migration") and any(
            wallet.cyclos_user_sync_needed and wallet._cyclos_running_plans()
            for wallet in self
        ):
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

    def cyclos_sync_user_fields(self):
        self.ensure_one()
        self._check_cyclos_wallet_write_access()
        return self.action_create_cyclos_plan()

    def cyclos_preview_import(self):
        self.ensure_one()
        self._check_cyclos_wallet_write_access()
        action = self.action_create_cyclos_plan()
        action["context"]["default_direction"] = "import"
        return action

    def action_create_cyclos_plan(self):
        """Open the standard plan form for one wallet or a list selection."""
        self.env["cyclos.user.sync"].check_access_rights("create")
        if not self or self.exists() != self:
            raise UserError(_("Select wallets that have an existing Cyclos user."))
        self.check_access_rights("read")
        self.check_access_rule("read")
        if any(wallet.type != "cyclos" or not wallet.cyclos_id for wallet in self):
            raise UserError(_("Select wallets that have an existing Cyclos user."))
        currency = self.alt_currency_id
        if len(currency) != 1 or any(wallet.alt_currency_id != currency for wallet in self):
            raise UserError(_("Select Cyclos wallets of the same currency."))
        domain = [("id", "=", self.id)] if len(self) == 1 else [("id", "in", self.ids)]
        action = self.env["ir.actions.actions"]._for_xml_id("lcc_cyclos_base.action_cyclos_user_sync_new")
        action["context"] = {"default_currency_id": currency.id, "default_direction": "export",
                             "default_wallet_domain": repr(domain)}
        return action

    def _cyclos_read_group(self, timeout=None):
        """Read membership without changing the wallet or registering a group."""
        self.ensure_one()
        return json.loads(self.alt_currency_id._cyclos_rest_call(
            "GET", f"/{self.cyclos_id}/group", timeout=timeout,
        ).text)["group"]

    def _cyclos_prepare_user_fields(self, values, sources):
        """Read the remote state and prepare the differences and HTTP requests."""
        self.ensure_one()
        currency = self.alt_currency_id
        holder = self.partner_id.display_name
        user_values, address_values = split_cyclos_values(values)
        user_path = f"/users/{self.cyclos_id}"
        edit_data, listing, default = self._cyclos_read_user_state(bool(address_values))
        user = edit_data["user"]
        kinds = self._cyclos_custom_kinds(edit_data)
        address = self._cyclos_address_request(address_values, listing, default)
        configuration = address and address[3]
        lines, requests_to_send, stripped = [], [], {}

        def diff(name, before, after):
            line = self._cyclos_field_change(
                name, after, before, never_empty=sources[name].never_empty,
                equal=self._cyclos_canonical_equal(kinds.get(name), after, before),
            )
            if line:
                line["odoo_value"] = values.get(name, "")
                lines.append(line)
                return line["action"]

        for name, value in user_values.items():
            diff(name, self._cyclos_remote_field(name, user, {}), value)
        changed = {line["name"]: line["odoo_value"] for line in lines if line["action"] != "keep"}
        if changed:
            requests_to_send.append(
                dict(
                    method="PUT", entrypoint=user_path,
                    data=currency._cyclos_user_payload(changed, user),
                )
            )
        if address:
            method, path, payload, _configuration, previous = address
            count = len(lines)
            desired_location = payload.get("location") or {}
            old_location = previous.get("location") or {}
            same_location = all(
                old_location.get(key) == desired_location.get(key)
                for key in ("latitude", "longitude")
            )
            for name in address_values:
                old, new = previous, payload
                key = name
                if name in ADDRESS_LOCATION_FIELDS:
                    if same_location:
                        continue
                    old, new = old_location, desired_location
                    key = name.split(".", 1)[1]
                    if old.get(key) == new.get(key):
                        continue
                action = diff(ADDRESS_PREFIX + name, old.get(key), new.get(key))
                if action == "keep" and key != name:
                    payload["location"] = previous["location"]
                if method == "PUT" and key == name and action in (None, "keep"):
                    ## Preserve the exact representation of untouched fields.
                    if key in old:
                        payload[key] = old[key]
                    else:
                        payload.pop(key, None)
            if any(line["action"] != "keep" for line in lines[count:]):
                if method == "PUT":
                    if same_location and "location" in previous:
                        payload["location"] = previous["location"]
                    stripped = self._cyclos_account_for_address_stripping(
                        previous, configuration, payload, lines, sources
                    )
                requests_to_send.append(
                    dict(method=method, entrypoint=path, data=payload)
                )
        kept = {line["name"] for line in lines if line["action"] == "keep"}
        checked = {
            name: value for name, value in values.items()
            if name not in kept and name not in stripped
        }
        currency._cyclos_check_editable(
            checked, edit_data["profileFieldActions"], holder, configuration
        )
        required = currency._cyclos_required_fields(edit_data, configuration)
        currency._cyclos_check_required(
            checked, required, holder, self.cyclos_group_id,
            complete={name for name in required if name.startswith(ADDRESS_PREFIX)}
            if address and address[0] == "POST" else (),
        )
        enabled_fields = sorted(configuration["enabledFields"]) if configuration else False
        return lines, requests_to_send, enabled_fields

    @staticmethod
    def _cyclos_custom_kinds(data):
        """Read the type declared in Cyclos's custom field descriptors."""
        return {field["internalName"]: field.get("type")
                for field in data.get("customFields", ())}

    @staticmethod
    def _cyclos_canonical_equal(kind, left, right):
        """Compare known Cyclos scalar types without changing payload spelling."""
        if left is None or right is None or left == "" or right == "":
            return False
        left, right = to_cyclos_text(left), to_cyclos_text(right)
        try:
            if kind in ("integer", "decimal"):
                return Decimal(left) == Decimal(right)
            if kind == "boolean":
                return left.lower() == right.lower() and left.lower() in ("true", "false")
            if kind == "date":
                dates = [datetime.fromisoformat(value.replace("Z", "+00:00"))
                         for value in (left, right)]
                return all(not any((d.hour, d.minute, d.second, d.microsecond))
                           for d in dates) and dates[0].date() == dates[1].date()
        except (ValueError, InvalidOperation):
            return False
        return False

    def _cyclos_field_change(self, name, odoo, cyclos, importing=False, equal=False, never_empty=True):
        """Describe a difference from the destination's point of view."""
        odoo, cyclos = to_cyclos_text(odoo), to_cyclos_text(cyclos)
        ## Cyclos trims stored text. Keep the original spelling for actual changes.
        if equal or odoo.strip() == cyclos.strip():
            return None
        before, after = (odoo, cyclos) if importing else (cyclos, odoo)
        action = "fill" if not before else "replace" if after else "empty"
        if action == "empty" and never_empty:
            action = "keep"
        return dict(name=name, cyclos_value=cyclos, odoo_value=odoo, action=action)

    @staticmethod
    def _cyclos_remote_field(name, user, address):
        """Look up basic, custom, and default-address fields in the read data."""
        if name in CYCLOS_BASIC_USER_FIELDS:
            return user.get(name)
        if not name.startswith(ADDRESS_PREFIX):
            return (user.get("customValues") or {}).get(name)
        name = name[len(ADDRESS_PREFIX):]
        if name in ADDRESS_LOCATION_FIELDS:
            _, name = name.split(".")
            return (address.get("location") or {}).get(name)
        return address.get(name)

    @staticmethod
    def _cyclos_import_value(record, field, value):
        """Convert Cyclos scalars to JSON-safe values accepted by Odoo write."""
        text = to_cyclos_text(value)
        if not text:
            return False
        if field.type in ("char", "text"):
            if record._name == "res.partner" and getattr(field, "name", None) == "website":
                text = record._clean_website(text)
            size = getattr(field, "size", None)
            if field.type == "char" and size and len(text) > size:
                raise ValueError(_("The value exceeds the field limit of %s characters.") % size)
            return text
        if field.type == "boolean":
            text = text.lower()
            if text not in ("true", "false"):
                raise ValueError(_("Expected true or false."))
            return text == "true"
        if field.type == "integer":
            number = int(text)
            if not -(2 ** 31) <= number < 2 ** 31:
                raise ValueError(_("Integer outside the Odoo field range."))
            return number
        if field.type == "float":
            number = float(text)
            if not math.isfinite(number):
                raise ValueError(_("Expected a finite number."))
            digits = field.get_digits(record.env) if hasattr(field, "get_digits") else None
            return float_round(number, precision_digits=digits[1]) if digits else number
        if field.type in ("date", "datetime"):
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if field.type == "date":
                if any((value.hour, value.minute, value.second, value.microsecond)):
                    raise ValueError(_("A date must be midnight in the source offset."))
                return fields.Date.to_string(value.date())
            if value.tzinfo:
                value = value.astimezone(timezone.utc).replace(tzinfo=None)
            return fields.Datetime.to_string(value)
        if field.type == "selection":
            for key in field.get_values(record.env):
                if str(key) == text:
                    return key
            raise ValueError(_("The value is not a selection key."))
        raise ValueError(_("The destination is not a writable stored scalar field."))

    @staticmethod
    def _cyclos_import_current(record, name):
        """Read the destination's scalar in the same format as a stored write."""
        record.check_access_rights("read")
        record.check_access_rule("read")
        record.check_field_access_rights("read", [name])
        value = record[name]
        kind = record._fields[name].type
        if kind == "date" and value:
            return fields.Date.to_string(value)
        if kind == "datetime" and value:
            return fields.Datetime.to_string(value)
        return value

    def _cyclos_import_propagation(self, name):
        """Detect Odoo's implicit writes to parents or descendants."""
        ## Inspect only topology, including children hidden by record rules.
        ## Odoo itself can propagate commercial values to those children.
        contact = self.partner_id.sudo().with_context(active_test=False)
        if name in contact._address_fields() and (
            contact.child_ids.filtered(lambda child: child.type == "contact")
            or (contact.parent_id and contact.type == "contact")
        ):
            return _("Odoo would synchronize this address with other contacts.")
        if name in contact._commercial_fields() and (
            contact.child_ids or contact.commercial_partner_id != contact
        ):
            return _("Odoo would synchronize this commercial field with other contacts.")
        return False

    @staticmethod
    def _cyclos_source_reported(name, user, address):
        """Distinguish a missing key from an explicitly empty Cyclos value."""
        if name in CYCLOS_BASIC_USER_FIELDS:
            return name in user
        if not name.startswith(ADDRESS_PREFIX):
            return name in (user.get("customValues") or {})
        if address is None:
            return False
        name = name[len(ADDRESS_PREFIX):]
        if name in ADDRESS_LOCATION_FIELDS:
            return "location" in address and (
                not address["location"] or name.split(".")[1] in address["location"]
            )
        return name in address

    @staticmethod
    def _cyclos_import_equal(current, planned, kind):
        """Compare values as stored by Odoo, which represents empty numbers as zero."""
        if kind in ("integer", "float"):
            return (current or 0) == (planned or 0)
        return current == planned or (current in (False, None, "") and planned in (False, None, ""))

    def _cyclos_import_matches(self, field, before, after, kind, raw):
        """Use Cyclos lexical equivalences only for Odoo text fields."""
        return self._cyclos_import_equal(before, after, field.type) or (
            field.type in ("char", "text")
            and self._cyclos_canonical_equal(kind, before, raw)
        )

    def _cyclos_prepare_import(self, chosen, never_empty):
        """Read Cyclos and prepare local writes without mutating either destination."""
        edit_data, _listing, default = self._cyclos_read_user_state(
            any(line.name.startswith(ADDRESS_PREFIX) for line, _ in chosen)
        )
        lines, writes, skipped = [], [], []
        user = edit_data["user"]
        kinds = self._cyclos_custom_kinds(edit_data)
        address = default[1]["address"] if default else None
        for mapping, (role, name) in chosen:
            reason = self._cyclos_import_propagation(name) if role == "contact" else False
            if not reason and not self._cyclos_source_reported(mapping.name, user, address):
                reason = _("Cyclos did not report this field or address.")
            if reason:
                skipped.append((mapping, "unavailable", reason))
                continue
            record = self.partner_id if role == "contact" else self
            field = record._fields[name]
            before = self._cyclos_import_current(record, name)
            raw = self._cyclos_remote_field(mapping.name, user, address or {})
            try:
                after = self._cyclos_import_value(record, field, raw)
                local_empty = before is False or before is None or before == ""
                if mapping.name in ADDRESS_LOCATION_FIELDS and before == 0:
                    local_empty = True
                line = self._cyclos_field_change(
                    mapping.name, None if local_empty else before,
                    None if after is False and raw in (None, "") else after,
                    importing=True,
                    never_empty=never_empty, equal=self._cyclos_import_matches(
                        field, before, after, kinds.get(mapping.name), raw,
                    ),
                )
            except (TypeError, ValueError, OverflowError) as error:
                raise UserError(_("Cannot import Cyclos field %(field)s: %(error)s") % {
                    "field": mapping.name, "error": str(error),
                }) from error
            if line:
                lines.append(line)
                if line["action"] != "keep":
                    writes.append(dict(target=role, field=name, before=before, value=after))
        return lines, writes, skipped

    def _cyclos_account_for_address_stripping(self, previous, configuration, payload, lines, sources):
        """Show or refuse the fields Cyclos itself would clear on address PUT."""
        disabled = set(ADDRESS_CONFIGURABLE_FIELDS) - set(configuration["enabledFields"])
        stripped = {
            ADDRESS_PREFIX + name: to_cyclos_text(previous[name])
            for name in sorted(disabled)
            if to_cyclos_text(previous.get(name))
        }
        if stripped and any(plan.never_empty for name, plan in sources.items()
                            if name.startswith(ADDRESS_PREFIX)):
            raise UserError(_(
                "Saving this address would empty %(fields)s. Enable these fields "
                "in Cyclos's address configuration or turn off Never empty fields "
                "in Cyclos."
            ) % {"fields": ", ".join(stripped)})
        lines[:] = [line for line in lines if line["name"] not in stripped]
        for field, value in stripped.items():
            lines.append(dict(name=field, cyclos_value=value, odoo_value="", action="empty"))
            payload.pop(field[len(ADDRESS_PREFIX):], None)
        return stripped

    def _cyclos_address_listing(self):
        """Read the current addresses and creation permissions for this user."""
        self.ensure_one()
        return json.loads(self.alt_currency_id._cyclos_rest_call(
            "GET", f"/{self.cyclos_id}/addresses/list-data",
            timeout=CYCLOS_USER_SYNC_TIMEOUT,
        ).text)

    def _cyclos_read_user_state(self, include_address, address_path=None):
        """Read the user and, if requested, the address just updated or the current default."""
        self.ensure_one()
        currency = self.alt_currency_id
        user = json.loads(currency._cyclos_rest_call(
            "GET", f"/users/{self.cyclos_id}/data-for-edit", timeout=CYCLOS_USER_SYNC_TIMEOUT
        ).text)
        if address_path:
            return user, None, (address_path, self._cyclos_read_address(address_path))
        if not include_address:
            return user, None, None
        listing = self._cyclos_address_listing()
        addresses = listing.get("addresses") or []
        defaults = [address for address in addresses if address.get("defaultAddress")]
        if addresses and len(defaults) != 1:
            raise UserError(_(
                "Cyclos gives the user of %(holder)s %(count)s default "
                "addresses: Odoo cannot tell which address to update."
            ) % {"holder": self.partner_id.display_name, "count": len(defaults)})
        if not defaults:
            return user, listing, None
        path = f"/addresses/{defaults[0]['id']}"
        return user, listing, (path, self._cyclos_read_address(path))

    def _cyclos_read_address(self, path):
        return json.loads(self.alt_currency_id._cyclos_rest_call(
            "GET", path + "/data-for-edit", timeout=CYCLOS_USER_SYNC_TIMEOUT
        ).text)

    def _cyclos_address_request(self, address_values, listing, default):
        """Return how to send the address fields ``address_values`` of the
        Cyclos user of the wallet: ``(method, entrypoint, address,
        configuration, previous_address)``, where ``configuration`` is the address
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
        if default:
            path, data = default
            if not data.get("canEdit"):
                raise UserError(
                    _("Cyclos does not let Odoo change the address of %s.") % holder
                )
            return (
                "PUT",
                path,
                currency._cyclos_address_payload(address_values, data["address"], holder),
                data,
                data["address"],
            )
        if not has_address(address_values):
            return None
        if not listing.get("canCreate"):
            raise UserError(
                _("Cyclos does not let Odoo give an address to the user of %s.") % holder
            )
        data = json.loads(
            currency._cyclos_rest_call(
                "GET", f"/{self.cyclos_id}/addresses/data-for-new",
                timeout=CYCLOS_USER_SYNC_TIMEOUT,
            ).text
        )
        return (
            "POST",
            f"/{self.cyclos_id}/addresses",
            currency._cyclos_address_payload(
                address_values, {**(data.get("address") or {}), **NEW_CYCLOS_ADDRESS}, holder
            ),
            data,
            {},
        )

    def _cyclos_record_sync_error(self, error, refused):
        """Record on the wallet that sending its Cyclos user fields failed
        with ``error``, ``refused`` being the values refused."""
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

    @api.model
    def _cron_cyclos_sync_user_fields(self):
        """Process the next batch from the synchronization plan queue."""
        self.env["cyclos.user.sync"]._process_queue(CYCLOS_USER_SYNC_BATCH)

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
