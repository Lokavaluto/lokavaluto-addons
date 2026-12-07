import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

LEGACY_RULE_XMLID = "lcc_comchain_base.res_partner_portal_comchain_rule"


def migrate(cr, version):
    ## This rule let every portal user read and write the partners of
    ## all comchain wallet owners.  It was created ``noupdate``: no
    ## longer declaring it leaves it in existing databases.
    env = api.Environment(cr, SUPERUSER_ID, {})
    rule = env.ref(LEGACY_RULE_XMLID, raise_if_not_found=False)
    if not rule:
        _logger.info("%s already removed", LEGACY_RULE_XMLID)
        return
    ## Deleting the rule also deletes its XML ID.
    rule.unlink()
    _logger.info("Removed %s", LEGACY_RULE_XMLID)
