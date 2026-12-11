import json
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse

import requests
from requests.auth import HTTPBasicAuth
from werkzeug.exceptions import NotFound

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.osv import expression
from odoo.tools.safe_eval import safe_eval

from .cyclos_user_field import (
    ADDRESS_CONFIGURABLE_FIELDS,
    ADDRESS_LOCATION_FIELDS,
    ADDRESS_PREFIX,
    CYCLOS_BASIC_USER_FIELDS,
    DEFAULT_CYCLOS_USER_FIELDS,
    leaf_paths,
    split_cyclos_values,
    watched_path,
)

_logger = logging.getLogger(__name__)

## Cyclos ids are numbers, internal names are not.
CYCLOS_ID_PATTERN = re.compile(r"^-?[0-9]+$")


class AlternativeCurrency(models.Model):
    """An alternative currency is a currency managed by Odoo on a external financial backend.
    Each currency can have its own parameters and its wallets.
    This inheritance adds fields and methods to support Cyclos engine.
    """

    _inherit = "res.alt.currency"

    engine = fields.Selection(
        selection_add=[("cyclos", "Cyclos")],
        ondelete={"cyclos": "cascade"},
    )

    cyclos_server_url = fields.Char(string="Url for cyclos server", tracking=True)
    ## Cyclos administrator credentials: Settings administrators only, and
    ## not tracked, as the chatter history would keep a copy of each value.
    cyclos_client_token = fields.Char(
        string="Client token auth for cyclos server", groups="base.group_system"
    )

    cyclos_server_login = fields.Char(
        string="Login for cyclos server", groups="base.group_system"
    )

    cyclos_server_principal_type = fields.Char(
        string="Login type for cyclos server",
        help="Value of the ``Principal-Type`` HTTP header sent with the login "
        "on every request to Cyclos: internal name of the user "
        "identification method the login belongs to (for instance "
        "``username`` or ``email``, or ``*`` to try all methods). Leave "
        "empty to use the default identification method of the Cyclos "
        "``webServices`` channel.",
        tracking=True,
    )

    cyclos_server_password = fields.Char(
        string="Password for cyclos server", groups="base.group_system"
    )

    cyclos_credit_payment_type_user = fields.Char(
        string="Cyclos payment type to credit a user wallet",
        help="Internal name of the Cyclos payment type (``<system account "
        "type>.<transfer type>``) used to credit the wallet of a "
        "person.",
        default="debit.toUser",
        tracking=True,
    )

    cyclos_credit_payment_type_pro = fields.Char(
        string="Cyclos payment type to credit a company wallet",
        help="Internal name of the Cyclos payment type (``<system account "
        "type>.<transfer type>``) used to credit the wallet of a "
        "company.",
        default="debit.toPro",
        tracking=True,
    )

    cyclos_reconversion_account_type = fields.Char(
        string="Cyclos reconversion account type",
        help="Internal name of the Cyclos system account type receiving "
        "the payments that wallets send for reconversion.",
        default="debit",
        tracking=True,
    )

    cyclos_password_type = fields.Char(
        string="Cyclos password type of wallets",
        help="Internal name or id of the Cyclos password type of wallet "
        "users: Odoo gives it a temporary random value when it creates a "
        "wallet user, and sets it when it forces the password of a wallet "
        "user.",
        default="-4307382460900696903",
        tracking=True,
    )

    cyclos_web_url = fields.Char(
        string="Cyclos web address",
        help="Address of the Cyclos web interface (for instance "
        "``https://cyclos.example.org``), where Odoo sends the holder of "
        "a new wallet, already logged in, to choose their password.",
        tracking=True,
    )

    cyclos_password_setup_return_page = fields.Char(
        string="Cyclos page after the password is chosen",
        help="Internal name of a Cyclos content page (menu entry of type "
        "content page) that Cyclos shows once the holder of a new wallet "
        "has chosen their password; its content can send them on to "
        "Odoo. Leave empty to leave them on the Cyclos home page.",
        tracking=True,
    )

    cyclos_group_ids = fields.One2many(
        "cyclos.group",
        "alt_currency_id",
        string="Cyclos groups",
        help="Groups of the users of the Cyclos server, loaded from Cyclos.",
        ## Readable by the users who can read the groups: the currency
        ## stays readable by all.
        groups="base.group_user",
    )

    cyclos_group_rule_ids = fields.One2many(
        "cyclos.group.rule",
        "alt_currency_id",
        string="Cyclos group rules",
        help="Rules choosing the Cyclos group in which Odoo creates the user "
        "of a new wallet: the first active rule, by priority, whose holder "
        "domain matches the holder gives the group.",
        ## Readable by the users who can read the rules: the currency stays
        ## readable by all.
        groups="lcc_lokavaluto_app_connection.group_wallet_accounts_manager,"
        "base.group_system",
    )

    cyclos_user_field_ids = fields.One2many(
        "res.alt.currency.cyclos.user.field",
        "currency_id",
        string="Fields of Cyclos users",
        help="Fields of the Cyclos users of this currency that Odoo computes "
        "from their wallet and sends to Cyclos.",
        ## Readable by the users who can read the fields: the currency
        ## stays readable by all.
        groups="base.group_user",
    )
    cyclos_user_sync_domain = fields.Char(
        string="Synchronization scope",
        default="[]",
        required=True,
        help="Only existing Cyclos wallets matching this domain may be synchronized. "
        "Changing the domain can make a built entry stale before it is sent.",
    )
    cyclos_user_sync_auto = fields.Boolean(
        string="Automatic synchronization",
        default=False,
        help="Automatically synchronize pending wallets in scope. Turning this off "
        "pauses automatic work without clearing pending changes or preventing manual plans.",
    )
    cyclos_user_sync_never_empty = fields.Boolean(
        string="Never empty fields in Cyclos",
        default=True,
        help="Keep existing Cyclos values when Odoo's value is empty. Turning this "
        "off allows new builds to plan erasures; turning it on makes plans that "
        "would erase values stale before sending.",
    )
    cyclos_user_paths = fields.Text(
        string="Watched fields",
        readonly=True,
        copy=False,
        help="Fields read, from the wallet, to compute the Cyclos user fields "
        "of the wallets of this currency, one per line: when one of them "
        "changes, Odoo computes the fields again and sends those that "
        "changed.",
    )

    cyclos_debit_wallet_partner = fields.Many2one(
        "res.partner",
        string="Cyclos Debit Wallet Partner",
        tracking=True,
    )

    cyclos_date_last_reconversion_check = fields.Datetime(
        "Last reconversion date on Cyclos",
    )

    @api.model_create_multi
    def create(self, vals_list):
        """Give new Cyclos currencies the default Cyclos user fields, unless
        their lines are given."""
        for vals in vals_list:
            if vals.get("engine") == "cyclos" and "cyclos_user_field_ids" not in vals:
                vals["cyclos_user_field_ids"] = self._default_cyclos_user_field_commands()
        return super().create(vals_list)

    @api.onchange("engine")
    def _onchange_engine_cyclos_user_fields(self):
        if self.engine == "cyclos" and not self.cyclos_user_field_ids:
            self.cyclos_user_field_ids = self._default_cyclos_user_field_commands()

    @api.model
    def _default_cyclos_user_field_commands(self, mapped=()):
        """Return the commands adding the default Cyclos user fields, but
        those of the Cyclos fields ``mapped``."""
        return [
            (0, 0, {"name": name, "value": value})
            for name, value in DEFAULT_CYCLOS_USER_FIELDS
            if name not in mapped
        ]

    def get_currency_json_data(self):
        """Return normalized currency's data."""
        res = super().get_currency_json_data()
        if self.engine != "cyclos":
            return res

        res["type"] = "{}:{}".format(
            "cyclos",
            self.get_cyclos_server_domain(),
        )
        return res

    def cyclos_group_rule_for_partner(self, partner):
        """Return the Cyclos group rule giving the group of ``partner``'s new
        Cyclos user, or an empty recordset if no rule matches."""
        self.ensure_one()
        partner.ensure_one()
        rules = (
            self.env["cyclos.group.rule"]
            .sudo()
            .search([("alt_currency_id", "=", self.id)], order="sequence, id")
        )
        return next(
            (rule for rule in rules if rule._matching_partners(partner)),
            rules.browse(),
        )

    def cyclos_load_groups(self):
        """Add the groups in which Cyclos lets Odoo register users to the
        groups of the currency, and bring their labels up to date."""
        self.ensure_one()
        ## The groups are written as superuser: only those who may change the
        ## currency may load them.
        self.check_access_rights("write")
        self.check_access_rule("write")
        groups = json.loads(
            self._cyclos_rest_call("GET", "/users/groups-for-registration").text
        )
        for group in groups:
            self._cyclos_group(group)

    def _cyclos_group(self, cyclos_group):
        """Return the group of the currency for ``cyclos_group``, a group as
        Cyclos returns it (``id``, ``internalName``, ``name``), adding it or
        bringing it up to date."""
        self.ensure_one()
        Group = self.env["cyclos.group"].sudo()
        internal_name = cyclos_group.get("internalName") or False
        values = {
            "cyclos_id": cyclos_group["id"],
            "internal_name": internal_name,
            "name": cyclos_group.get("name") or internal_name or cyclos_group["id"],
        }
        domain = [("alt_currency_id", "=", self.id)]
        group = Group.search(domain + [("cyclos_id", "=", cyclos_group["id"])])
        if not group and internal_name:
            group = Group.search(
                domain + [("internal_name", "=", internal_name), ("cyclos_id", "=", False)]
            )
        if not group:
            return Group.create({**values, "alt_currency_id": self.id})
        changed = {name: value for name, value in values.items() if group[name] != value}
        if changed:
            group.write(changed)
        return group

    def _cyclos_group_for_reference(self, reference):
        """Return the group of the currency that Cyclos designates by
        ``reference`` (an internal name, or the id of a group without
        one), adding it if Odoo does not know it."""
        self.ensure_one()
        Group = self.env["cyclos.group"].sudo()
        is_id = bool(CYCLOS_ID_PATTERN.match(reference))
        key = "cyclos_id" if is_id else "internal_name"
        group = Group.search([("alt_currency_id", "=", self.id), (key, "=", reference)])
        return group or Group.create(
            {"alt_currency_id": self.id, "name": reference, key: reference}
        )

    def get_cyclos_server_domain(self):
        self.ensure_one()
        url = self.cyclos_server_url
        if not url:
            msg = "Cyclos URL in Odoo configuration is empty"
            raise NotFound(msg)
        parsed_uri = urlparse(url)
        if not parsed_uri or not parsed_uri.netloc:
            msg = f"Cyclos URL {url!r} in Odoo configuration is not a valid url"
            raise ValueError(
                msg,
            )
        if not re.search(
            r"^[a-z0-9-]+(\.[a-z0-9-]+)*(:[0-9]+)?$",
            parsed_uri.netloc.lower(),
        ):
            msg = f"domain {parsed_uri.netloc!r} in Odoo URL {url!r} configuration is not valid"
            raise ValueError(
                msg,
            )
        return parsed_uri.netloc

    def _cyclos_rest_call(
        self,
        method,
        entrypoint,
        data=None,
        api_login=False,
        api_password=False,
        headers=None,
        timeout=None,
        body=None,
    ):
        """Call the Cyclos REST API, as Odoo's account unless ``api_login``
        and ``api_password`` are given; ``headers`` override the default
        HTTP headers. ``body`` is already serialized and sent verbatim."""
        if data is None:
            data = {}
        self.ensure_one()
        default_headers = {"Content-type": "application/json", "Accept": "text/plain"}
        if self.cyclos_server_principal_type:
            default_headers["Principal-Type"] = self.cyclos_server_principal_type
        headers = {**default_headers, **(headers or {})}
        requests.packages.urllib3.disable_warnings()
        ## Every user's Cyclos calls (login, top-up...) run as the
        ## administrator, whose credentials users cannot read.
        if not api_login:
            api_login = self.sudo().cyclos_server_login
        if not api_password:
            api_password = self.sudo().cyclos_server_password
        api_url = f"{self.cyclos_server_url}{entrypoint}"
        res = requests.request(
            method.lower(),
            api_url,
            auth=HTTPBasicAuth(api_login, api_password),
            verify=False,
            data=json.dumps(data) if body is None else body,
            headers=headers,
            **({"timeout": timeout} if timeout is not None else {}),
        )
        try:
            res.raise_for_status()
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                msg = f"404 when trying to reach cyclos on {api_url}"
                raise Exception(msg) from e
            try:
                _logger.debug(e.response.json())
            except ValueError:
                _logger.debug(e.response.text)
                msg = f"Non-json output from cyclos on {api_url}"
                raise Exception(msg) from e

            if e.response.status_code == 422:
                msg = self.build_cyclos_error_message(e)
                if msg != "":
                    msg = "Cyclos serveur complained about:\n{}".format("\n".join(msg))
                    raise ValueError(
                        msg,
                        e.response,
                    )
            raise
        return res

    def _cyclos_user_values_and_paths(self, wallet):
        """Return the Cyclos user fields computed for ``wallet``, and the
        paths, from the wallet, of the fields read to compute them."""
        paths = set()
        values = self._cyclos_user_values(wallet, paths)
        return values, leaf_paths(paths)

    def _cyclos_user_values(self, wallet, paths=None):
        """Return the Cyclos user fields computed for ``wallet``; the paths
        of the fields read are added to ``paths``, also when the
        computation fails."""
        self.ensure_one()
        if paths is None:
            paths = set()
        return {
            line.name: line._cyclos_text(wallet, paths)
            for line in self._cyclos_user_lines(wallet.cyclos_group_id)
        }

    def _cyclos_user_lines(self, group):
        """Return the lines of the mapping giving the Cyclos user fields of
        the users of ``group``: for each Cyclos field, the line naming the
        group, or else the line for all groups."""
        self.ensure_one()
        lines = {}
        for line in self.cyclos_user_field_ids:
            if line.group_ids and group not in line.group_ids:
                continue
            if line.name in lines and not line.group_ids:
                continue
            lines[line.name] = line
        return self.env["res.alt.currency.cyclos.user.field"].concat(*lines.values())

    def _cyclos_watched_paths(self):
        """Return the paths of ``cyclos_user_paths``."""
        self.ensure_one()
        return set((self.cyclos_user_paths or "").split())

    def _cyclos_mapping_changed(self):
        """Compute the wallets of these currencies with their new mapping,
        refusing it if it reads fields Odoo cannot watch; their watched
        fields are replaced by those read, at commit time."""
        Wallet = self.env["res.partner.backend"]
        data = Wallet._cyclos_user_fields_precommit_data()
        data["reset"].update(self.ids)
        self.env.flush_all()
        for currency in self:
            for path in sorted(leaf_paths(data["paths"].get(currency.id, ()))):
                try:
                    watched_path(self.pool, Wallet._name, path)
                except ValueError as e:
                    raise UserError(
                        _(
                            "Odoo cannot follow the changes of %(path)s, read "
                            "by the Cyclos user fields of %(currency)s: %(error)s."
                        )
                        % {"path": path, "currency": currency.display_name, "error": e}
                    ) from e

    def _cyclos_watch_paths(self, collected, reset_ids):
        """Add the paths ``collected`` (by currency id) to the watched fields
        of their currency, replacing those of the currencies of
        ``reset_ids``, then make Odoo watch them."""
        for currency in self.browse(set(collected) | set(reset_ids)).exists():
            old = currency._cyclos_watched_paths()
            new = set(collected.get(currency.id, ()))
            if currency.id not in reset_ids:
                new |= old
            new = leaf_paths(new)
            if new != old:
                currency.cyclos_user_paths = "\n".join(sorted(new)) or False
        self.env.flush_all()
        self.env["res.partner.backend"]._cyclos_watch_user_values_depends()

    def _cyclos_user_payload(self, values, user):
        """Return the Cyclos ``user`` object with the fields of the user in
        ``values`` applied; those of its address are sent apart.

        Basic fields (name, login, e-mail) are keys of the user; the others
        are its custom fields.
        """
        values, _address = split_cyclos_values(values)
        custom = {k: v for k, v in values.items() if k not in CYCLOS_BASIC_USER_FIELDS}
        basic = {k: v for k, v in values.items() if k in CYCLOS_BASIC_USER_FIELDS}
        return {
            **user,
            **basic,
            "customValues": {**user.get("customValues", {}), **custom},
        }

    def _cyclos_address_payload(self, address_values, address, holder):
        """Return the Cyclos ``address`` object with the address fields
        ``address_values`` applied.

        The position is set when the latitude and the longitude are both
        given; when both are empty it is removed, and Cyclos locates the
        address itself.
        """
        payload = {
            **address,
            **{
                name: value
                for name, value in address_values.items()
                if name not in ADDRESS_LOCATION_FIELDS
            },
        }
        latitude, longitude = (address_values.get(name) for name in ADDRESS_LOCATION_FIELDS)
        if latitude is None and longitude is None:
            return payload
        if (latitude is None) != (longitude is None) or bool(latitude) != bool(longitude):
            raise UserError(
                _(
                    "The address of %(holder)s needs both a latitude and a "
                    "longitude, or neither: map both %(latitude)s and "
                    "%(longitude)s in the Cyclos user fields of %(currency)s."
                )
                % {
                    "holder": holder,
                    "latitude": ADDRESS_PREFIX + ADDRESS_LOCATION_FIELDS[0],
                    "longitude": ADDRESS_PREFIX + ADDRESS_LOCATION_FIELDS[1],
                    "currency": self.display_name,
                }
            )
        if not latitude:
            payload["location"] = None
            return payload
        try:
            payload["location"] = {
                "latitude": float(latitude),
                "longitude": float(longitude),
            }
        except ValueError as e:
            raise UserError(
                _("The position of the address of %(holder)s is not a number: %(error)s")
                % {"holder": holder, "error": e}
            ) from e
        return payload

    def _cyclos_check_editable(self, values, field_actions, holder, address_configuration=None):
        """Refuse ``values`` holding fields Cyclos would not set.

        Cyclos silently ignores fields its permissions do not let Odoo set:
        ``field_actions`` is the ``profileFieldActions`` of its
        ``data-for-new`` or ``data-for-edit`` answer. It empties the fields
        of an address that its address configuration does not use:
        ``address_configuration`` is the configuration (``enabledFields``)
        of the address Odoo sends, ``None`` when it sends none, the fields
        of the address being then left out.
        """
        user_values, address_values = split_cyclos_values(values)
        if address_configuration is None:
            address_values = {}
        else:
            enabled = set(address_configuration["enabledFields"])
            disabled = sorted(
                ADDRESS_PREFIX + name
                for name in address_values
                if name in ADDRESS_CONFIGURABLE_FIELDS and name not in enabled
            )
            if disabled:
                raise UserError(
                    _(
                        "The Cyclos addresses of the user of %(holder)s do not "
                        "use %(fields)s: Cyclos would empty them. Remove them "
                        "from the Cyclos user fields of %(currency)s, or use "
                        "them in the address configuration of Cyclos."
                    )
                    % {
                        "holder": holder,
                        "fields": ", ".join(disabled),
                        "currency": self.display_name,
                    }
                )
        address_editable = field_actions.get("address", {}).get("edit")
        refused = sorted(
            [
                name
                for name in user_values
                if not field_actions.get(name, {}).get("edit")
            ]
            + ([] if address_editable else [ADDRESS_PREFIX + name for name in address_values])
        )
        if not refused:
            return
        if len(refused) == 1:
            message = _(
                "Cyclos does not let Odoo set the field %(fields)s of the "
                "user of %(holder)s: remove it from the Cyclos user fields of "
                "%(currency)s, or give Odoo's Cyclos account the right to "
                "edit it."
            )
        else:
            message = _(
                "Cyclos does not let Odoo set the fields %(fields)s of the "
                "user of %(holder)s: remove them from the Cyclos user fields "
                "of %(currency)s, or give Odoo's Cyclos account the right to "
                "edit them."
            )
        raise UserError(
            message
            % {
                "fields": ", ".join(refused),
                "holder": holder,
                "currency": self.display_name,
            }
        )

    def _cyclos_required_fields(self, data, address_configuration=None):
        """Return the Cyclos user fields that Cyclos requires: ``data`` is
        its ``data-for-new`` or ``data-for-edit`` answer for the user,
        ``address_configuration`` the configuration of the address Odoo
        sends (``None`` when it sends none)."""
        field_actions = data["profileFieldActions"]
        required = {"name"} & set(field_actions)
        if "username" in field_actions and not data.get("generatedUsername", True):
            required.add("username")
        if data.get("emailRequired"):
            required.add("email")
        required |= {
            field["internalName"]
            for field in data.get("customFields", [])
            if field.get("required")
        }
        if address_configuration is not None:
            required |= {
                ADDRESS_PREFIX + name
                for name in address_configuration.get("requiredFields", [])
            }
        return required

    def _cyclos_check_required(self, values, required, holder, group, complete=()):
        """Refuse ``values`` leaving empty a field that Cyclos requires
        (``required``) for the users of ``group``. A field missing from
        ``values`` keeps its value in Cyclos, unless it is in ``complete``,
        the fields Cyclos has no value for yet."""
        missing = sorted(
            name
            for name in required
            if not values.get(name) and (name in values or name in complete)
        )
        if not missing:
            return
        raise UserError(
            _(
                "Cyclos requires %(fields)s of the users of the group %(group)s, "
                "but the Cyclos user fields of %(currency)s give no value to "
                "them for %(holder)s."
            )
            % {
                "fields": ", ".join(missing),
                "group": group.display_name or "?",
                "currency": self.display_name,
                "holder": holder,
            }
        )

    def _cyclos_sync_scope(self):
        """Return the domain for existing Cyclos wallets eligible for a plan."""
        self.ensure_one()
        scope = safe_eval(self.cyclos_user_sync_domain)
        if not isinstance(scope, list):
            raise ValueError(_("a domain is a list, not %r") % (scope,))
        return expression.AND(
            [
                [
                    ("alt_currency_id", "=", self.id),
                    ("type", "=", "cyclos"),
                    ("cyclos_id", "!=", False),
                ],
                scope,
            ]
        )

    @api.constrains("cyclos_user_sync_domain")
    def _check_cyclos_sync_scope(self):
        """Reject domains that cannot be searched on wallets."""
        for currency in self:
            try:
                self.env["res.partner.backend"].search(currency._cyclos_sync_scope(), limit=1)
            except (TypeError, ValueError, SyntaxError) as error:
                raise ValidationError(_("Invalid wallet synchronization domain: %s") % error) from error

    def write(self, vals):
        """Wake synchronization when an enabled currency's scope may expand."""
        result = super().write(vals)
        if {"cyclos_user_sync_auto", "cyclos_user_sync_domain"} & vals.keys() and any(
            self.mapped("cyclos_user_sync_auto")
        ):
            cron = self.env.ref(
                "lcc_cyclos_base.ir_cron_cyclos_sync_user_fields", raise_if_not_found=False
            )
            if cron:
                cron._trigger()
        return result

    def cyclos_sync_all_user_fields(self):
        """Create a synchronization plan for the currency's existing users."""
        return self._cyclos_preview_all("export")

    def cyclos_preview_import_all(self):
        """Queue an import preview for the currency's existing users."""
        return self._cyclos_preview_all("import")

    def _cyclos_preview_all(self, direction):
        """Check currency write access and preview all eligible existing users."""
        self.ensure_one()
        ## A currency form button calling Cyclos as its administrator for
        ## every wallet: only the users who may change the currency.
        self.check_access_rights("write")
        self.check_access_rule("write")
        wallets = self.env["res.partner.backend"].search(
            [
                ("alt_currency_id", "=", self.id),
                ("type", "=", "cyclos"),
                ("cyclos_id", "!=", False),
            ]
        )
        return self.env["cyclos.user.sync"]._preview(self, wallets, direction=direction)

    def build_cyclos_error_message(self, e):
        json_error = e.response.json()
        msg = ""
        if json_error.get("code") == "validation":
            if json_error.get("propertyErrors"):
                error = json_error.get("propertyErrors")
            elif json_error.get("generalErrors"):
                error = json_error.get("generalErrors")

            if isinstance(error, list):
                msg = ["  - %s" % v for v in error]
            elif isinstance(error, dict):
                msg = ["  - %s: %s" % (k, ", ".join(v)) for k, v in error.items()]
            else:
                msg = repr(error)
        return msg

    def _retrieve_last_debit_transactions(self, start=None, end=None):
        """Retrieve the last debit transactions from the Cyclos backend.

        A list of transactions (dictionary) is expected, with the
        following data:

        - wallet_uri: the uri of the wallet that sent the debit transaction
          (``<currency uri>/wallet/<wallet ident>``),
        - amount: the amount debited from the wallet,
        - transaction_id: the transaction ID in the digital currency backend
        - transaction_date: the timestamp of the transaction.

        """

        self.ensure_one()
        yield from super()._retrieve_last_debit_transactions(start, end)

        if self.engine != "cyclos":
            return

        # Retrieve all the debit transactions since the last check
        # minus 1 min
        backend_ident = f"cyclos://{self.get_cyclos_server_domain()}"

        # we need dates on ISO8601 format "1970-01-01T00:00:00.000",
        # then encoded to be in an URL
        if start is not None:
            if not isinstance(start, str):
                raise ValueError("Start date must be a string in ISO8601 format")
            start_date = start
        else:
            if self.cyclos_date_last_reconversion_check:
                start_date = (
                    self.cyclos_date_last_reconversion_check - timedelta(minutes=1)
                ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            else:
                start_date = "1970-01-01T00:00:00.000"
        encoded_start_date = quote(start_date, safe="")

        if end is not None:
            if not isinstance(end, str):
                raise ValueError("End date must be a string in ISO8601 format")
            encoded_end_date = quote(end, safe="")
            period_range = (
                f"datePeriod={encoded_start_date}&datePeriod={encoded_end_date}"
            )
            _logger.info(
                f"Start reconversion check on Cyclos from {start_date} to {end}"
            )
        else:
            period_range = f"datePeriod={encoded_start_date}"
            _logger.info(
                f"Start reconversion check on Cyclos from {start_date} to now"
            )

        # Set all the search criteria in the REST request entrypoint
        entrypoint = (
            f"/transactions?{period_range}&orderBy=dateAsc"
            f"&toAccountTypes={quote(self.cyclos_reconversion_account_type, safe='')}"
        )

        # Get the transactions from Cyclos
        response = self._cyclos_rest_call("GET", entrypoint)
        transactions = json.loads(response.text)

        _logger.info(
            f"{len(transactions)} transactions found from Cyclos."
        )
        for tx in transactions:
            date_tx = datetime.utcfromtimestamp(
                datetime.fromisoformat(tx["date"]).timestamp(),
            )
            if ("{:0.2f}".format(float(tx["amount"]))) != tx["amount"]:
                msg = "Could not convert amount {!r} to float reliably".format(
                    tx["amount"],
                )
                raise ValueError(
                    msg,
                )
            yield {
                "wallet_uri": f"{self.uri}/wallet/{tx['from']['user']['id']}",
                "amount": float(tx["amount"]),
                "transaction_id": tx["id"],
                "backend_ident": backend_ident,
                "transaction_date": date_tx,
            }
            self.cyclos_date_last_reconversion_check = date_tx
            self.env.cr.commit()

    def _safe_wallet_partners(self):
        return [
            *super()._safe_wallet_partners(),
            self.cyclos_debit_wallet_partner,
        ]
