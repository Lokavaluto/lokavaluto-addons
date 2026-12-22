from collections import defaultdict

from odoo import SUPERUSER_ID, api
from odoo.tools import parse_version

from odoo.addons.lcc_cyclos_base.models.cyclos_user_field import (
    DEFAULT_CYCLOS_USER_FIELDS,
    evaluate_mapping_value,
    leaf_paths,
)


def migrate(cr, version):
    """Seed empty mappings and carry forward the pre-1.8 missing-name backfill."""
    ## Direct SQL deliberately does not trigger wallet recomputation or synchronization.
    names, values = zip(*DEFAULT_CYCLOS_USER_FIELDS)
    cr.execute("""
        INSERT INTO res_alt_currency_cyclos_user_field
            (mapping_id, currency_id, name, value, sequence,
             create_uid, write_uid, create_date, write_date)
        SELECT m.id, m.currency_id, defaults.name, defaults.value, 10,
               %s, %s, now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC'
          FROM res_alt_currency c
          JOIN cyclos_user_mapping m ON m.id = c.cyclos_user_mapping_id
         CROSS JOIN unnest(%s::varchar[], %s::varchar[]) WITH ORDINALITY
             AS defaults(name, value, position)
         WHERE c.engine = 'cyclos' AND NOT EXISTS (
             SELECT 1 FROM res_alt_currency_cyclos_user_field l
              WHERE l.mapping_id = m.id AND (NOT %s OR l.name = defaults.name)
         )
         ORDER BY m.id, defaults.position
        RETURNING currency_id, value
    """, (SUPERUSER_ID, SUPERUSER_ID, list(names), list(values),
          parse_version(version) < parse_version("16.0.1.8.0")))
    added_lines = cr.fetchall()
    if not added_lines:
        return
    ## Register the fields these lines read even for currencies whose existing
    ## wallet values may not be recomputed yet. Without a wallet, the lines of
    ## the coordinates read both of them.
    no_wallet = api.Environment(cr, SUPERUSER_ID, {})["res.partner.backend"]
    added_paths = defaultdict(set)
    for currency_id, value in added_lines:
        evaluate_mapping_value(value, no_wallet, added_paths[currency_id])
    cr.execute("SELECT id, cyclos_user_paths FROM res_alt_currency WHERE id IN %s",
               (tuple(added_paths),))
    for currency_id, paths in cr.fetchall():
        watched = leaf_paths(added_paths[currency_id] | set((paths or "").split()))
        cr.execute("UPDATE res_alt_currency SET cyclos_user_paths = %s WHERE id = %s",
                   ("\n".join(sorted(watched)), currency_id))
