import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = %s AND column_name = %s",
        (table, column),
    )
    return bool(cr.fetchone())


def migrate(cr, version):
    """Point each Cyclos group rule to the group of its currency that its
    group name designated, adding the group if needed, then drop the
    column of the names. Loading the groups from Cyclos completes them."""
    if not _column_exists(cr, "cyclos_group_rule", "cyclos_group"):
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    cr.execute(
        "SELECT id, alt_currency_id, cyclos_group FROM cyclos_group_rule "
        "WHERE cyclos_group_id IS NULL"
    )
    rows = cr.fetchall()
    for rule_id, currency_id, reference in rows:
        group = env["res.alt.currency"].browse(currency_id)._cyclos_group_for_reference(
            reference.strip()
        )
        cr.execute(
            "UPDATE cyclos_group_rule SET cyclos_group_id = %s WHERE id = %s",
            (group.id, rule_id),
        )
    _logger.info("Cyclos group rules pointed to the groups of their currency: %s", len(rows))
    cr.execute("ALTER TABLE cyclos_group_rule DROP COLUMN cyclos_group")
    env["cyclos.group.rule"].invalidate_model(["cyclos_group_id"])
