import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Add to each Cyclos currency the default Cyclos user fields it does not
    map yet: Odoo no longer sends the name, e-mail and address of new users
    unless lines give them. The values of existing wallets change, so Odoo
    sends them to Cyclos once updated."""
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False})
    Currency = env["res.alt.currency"]
    if "cyclos_user_mapping_id" in Currency._fields:
        ## The 1.14 migration adds missing default names on the new mappings.
        return
    for currency in Currency.search([("engine", "=", "cyclos")]):
        commands = Currency._default_cyclos_user_field_commands(
            set(currency.cyclos_user_field_ids.mapped("name"))
        )
        if commands:
            currency.write({"cyclos_user_field_ids": commands})
            _logger.info(
                "Cyclos user fields of %s: %s default lines added",
                currency.display_name,
                len(commands),
            )
