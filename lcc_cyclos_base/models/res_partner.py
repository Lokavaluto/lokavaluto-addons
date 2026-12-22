import json
import logging
import secrets
import string
from urllib.parse import urlencode

import requests
from odoo import _, models
from odoo.exceptions import AccessDenied, UserError

from .cyclos_user_field import (
    ADDRESS_PREFIX,
    NEW_CYCLOS_ADDRESS,
    dump_cyclos_values,
    has_address,
    split_cyclos_values,
)

_logger = logging.getLogger(__name__)

## Length of the temporary password given to a new Cyclos user: the
## maximum length of the login password type of the Cyclos instances
## Odoo connects to.
TEMPORARY_PASSWORD_LENGTH = 32
TEMPORARY_PASSWORD_ALPHABET = string.ascii_letters + string.digits

## Internal name of the Cyclos principal type a member logs in with.
CYCLOS_LOGIN_PRINCIPAL_TYPE = "username"
## Availability of a Cyclos profile element that users must have.
CYCLOS_REQUIRED = "required"


def temporary_password():
    """Return a random password for a new Cyclos user, until they choose theirs.

    It contains at least one lowercase letter, one uppercase letter and
    one digit, so that Cyclos password policies requiring them accept it.
    """
    while True:
        password = "".join(
            secrets.choice(TEMPORARY_PASSWORD_ALPHABET)
            for _i in range(TEMPORARY_PASSWORD_LENGTH)
        )
        if (
            any(c.islower() for c in password)
            and any(c.isupper() for c in password)
            and any(c.isdigit() for c in password)
        ):
            return password


def cyclos_login(registration_result):
    """Return the login of the user Cyclos created, from its answer."""
    logins = [
        principal["value"]
        for principal in registration_result.get("principals", [])
        if principal["type"]["internalName"] == CYCLOS_LOGIN_PRINCIPAL_TYPE
    ]
    if len(logins) != 1:
        raise UserError(
            _(
                "Cyclos created the user %s but did not return its login: "
                "Odoo cannot tell the new member how to log in. Check this "
                "user in Cyclos before creating the wallet again."
            )
            % registration_result["user"]["id"]
        )
    return logins[0]


class ResPartner(models.Model):
    """Inherits partner, adds Cyclos fields in the partner form, and functions."""

    _inherit = "res.partner"

    def _cyclos_add_user(self, alt_currency_id) -> None:
        """Create the Cyclos user and wallet of each partner.

        The fields of the user, and its address, are those that the
        elected mapping of the currency gives, for the group of the matching group
        rule; Odoo refuses to create a user lacking a field that Cyclos
        requires. Cyclos sends no e-mail. Odoo gives the user a random password
        that Cyclos marks as to be changed, keeps it on the wallet, and
        e-mails the member a link: the link opens a Cyclos session with
        that password, where Cyclos makes the member choose their own.
        Odoo forgets the temporary password once Cyclos reports the change.
        The member's e-mail is therefore required.
        """
        if not alt_currency_id.cyclos_web_url:
            raise UserError(
                _(
                    "%s has no Cyclos web address: set it on the currency "
                    "before creating Cyclos wallets."
                )
                % alt_currency_id.display_name
            )
        if not alt_currency_id.cyclos_user_mapping_id:
            raise UserError(
                _("%s has no Cyclos mapping: set 'Mapping used to create wallets' "
                  "on the currency before creating Cyclos wallets.")
                % alt_currency_id.display_name
            )
        for record in self:
            if not record.email:
                raise UserError(
                    _(
                        "%s has no e-mail address: Odoo needs it to send "
                        "the new member their login details."
                    )
                    % record.display_name
                )
            backend_obj = self.env["res.partner.backend"]
            rule = alt_currency_id.cyclos_group_rule_for_partner(record)
            if not rule:
                raise UserError(
                    _(
                        "No Cyclos group rule of %(currency)s matches "
                        "%(partner)s: add one on the currency to choose the "
                        "Cyclos group of their user."
                    )
                    % {
                        "currency": alt_currency_id.display_name,
                        "partner": record.display_name,
                    }
                )
            group = rule.cyclos_group_id
            holder = record.display_name
            ## The fields of the user and of its address all come from the
            ## mapping of the currency, computed on the wallet about to be
            ## created.
            values = alt_currency_id._cyclos_user_values(
                backend_obj.new(
                    {
                        "partner_id": record.id,
                        "alt_currency_id": alt_currency_id.id,
                        "cyclos_group_id": group.id,
                        "type": "cyclos",
                    }
                )
            )
            _user_values, address_values = split_cyclos_values(values)
            new_data = json.loads(
                alt_currency_id._cyclos_rest_call(
                    "GET",
                    f"/users/data-for-new?{urlencode({'group': group.reference()})}",
                ).text
            )
            address_configuration = new_data["addressConfiguration"]
            send_address = has_address(address_values)
            alt_currency_id._cyclos_check_editable(
                values,
                new_data["profileFieldActions"],
                holder,
                address_configuration if send_address else None,
            )
            address_required = (
                send_address
                or address_configuration.get("availability") == CYCLOS_REQUIRED
            )
            required = alt_currency_id._cyclos_required_fields(
                new_data, address_configuration if address_required else None
            )
            if address_required:
                ## Cyclos requires a name for the addresses of a new user.
                required.add(ADDRESS_PREFIX + "name")
            alt_currency_id._cyclos_check_required(
                values, required, holder, group, complete=required
            )
            password = temporary_password()
            data = {
                "group": group.reference(),
                ## Cyclos needs a value for each password type set at
                ## registration before it accepts to skip its activation
                ## e-mail. Marked as to be changed, it lets a session
                ## opened with it change it without asking for it again.
                "passwords": [
                    {
                        "type": alt_currency_id.cyclos_password_type,
                        "value": password,
                        "checkConfirmation": True,
                        "confirmationValue": password,
                        "forceChange": True,
                    },
                ],
                "skipActivationEmail": True,
            }
            data = alt_currency_id._cyclos_user_payload(values, data)
            if send_address:
                data["addresses"] = [
                    alt_currency_id._cyclos_address_payload(
                        address_values, NEW_CYCLOS_ADDRESS, holder
                    )
                ]
            try:
                res = alt_currency_id._cyclos_rest_call(
                    "POST",
                    "/users",
                    data=data,
                )
            except requests.exceptions.HTTPError as e:
                if e.response.status_code == 422:
                    msg = alt_currency_id.build_cyclos_error_message(e)
                    if msg != "":
                        msg = "Cyclos serveur complained about:\n{}".format(
                            "\n".join(msg)
                        )
                        raise ValueError(
                            msg,
                            e.response,
                        )
                raise

            data = json.loads(res.text)
            if data:
                _logger.debug(f"data: {data}")
                wallet = backend_obj.create(
                    {
                        "partner_id": record.id,
                        "alt_currency_id": alt_currency_id.id,
                        "cyclos_id": data.get("user")["id"]
                        if data.get("user", False)
                        else "",
                        "cyclos_login": cyclos_login(data),
                        "cyclos_group_id": group.id,
                        "cyclos_status": data.get("status", ""),
                        "name": "cyclos:{}".format(data.get("user")["id"]),
                        "type": "cyclos",
                        "cyclos_create_response": res.text,
                        "cyclos_user_values_sent": dump_cyclos_values(values),
                    },
                )
                wallet.sudo().write(
                    {
                        "cyclos_initial_password": password,
                        "cyclos_password_pending": True,
                    }
                )
                wallet.cyclos_send_password_setup_email()

    def _cyclos_ensure_wallet(self, alt_currency, cyclos_owner_id):
        """Guarantee the partner owns the ``res.partner.backend`` for the
        Cyclos identity ``cyclos_owner_id`` (the wallet owner id in Cyclos
        vocabulary).

        A partner may legitimately own several wallets; we only check
        whether the specific Cyclos owner id already has a backend:

        - if it exists for this partner -> idempotent, return it;
        - if it exists for a *different* partner -> integrity error, raise;
        - otherwise -> create it.
        """
        self.ensure_one()
        if not alt_currency:
            raise AccessDenied(
                _("No Cyclos currency to attach the wallet backend to.")
            )

        backend_obj = self.env["res.partner.backend"].sudo()

        existing = backend_obj.search(
            [
                ("type", "=", "cyclos"),
                ("alt_currency_id", "=", alt_currency.id),
                ("cyclos_id", "=", cyclos_owner_id),
            ]
        )
        if existing:
            other_partner = existing.filtered(lambda b: b.partner_id != self)
            if other_partner:
                raise AccessDenied(
                    _(
                        "Cyclos wallet %(cyclos)s is already attached to "
                        "another partner (%(others)s) for currency "
                        "%(currency)s."
                    )
                    % {
                        "cyclos": cyclos_owner_id,
                        "others": other_partner.mapped("partner_id.display_name"),
                        "currency": alt_currency.name,
                    }
                )
            return existing

        # ``type`` is a related field on ``alt_currency_id.engine``; it is
        # derived from the currency, not set explicitly.
        return backend_obj.create(
            {
                "partner_id": self.id,
                "alt_currency_id": alt_currency.id,
                "cyclos_id": cyclos_owner_id,
                "cyclos_status": "active",
                "name": "cyclos:{}".format(cyclos_owner_id),
            }
        )

    def show_app_access_buttons(self):
        # For Cyclos, we display the app access buttons on portal
        # only if the user has at least one activated Cyclos wallet
        res = super().show_app_access_buttons()
        for backend in self.lcc_backend_ids:
            if (backend.type == "cyclos") and (backend.status == "active"):
                res = True
                break
        return res
