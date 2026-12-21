from odoo import SUPERUSER_ID, api
from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Preserve attempt history and build the new definitions from the old columns."""
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False, "cyclos_sync_migration": True})
    env.flush_all()
    cr.execute("""
        SELECT c.id, COALESCE(NULLIF(c.name, ''), NULLIF(c.ident, ''), c.id::text),
               c.cyclos_user_mapping_id, COALESCE(to_jsonb(c)->>'cyclos_user_sync_domain', '[]'),
               COALESCE((to_jsonb(c)->>'cyclos_user_sync_never_empty')::boolean, true),
               COALESCE((to_jsonb(c)->>'cyclos_user_sync_auto')::boolean, false)
          FROM res_alt_currency c WHERE c.engine = 'cyclos'
    """)
    definitions = cr.fetchall()
    cr.execute("""
        SELECT p.id, p.currency_id, to_jsonb(p)->>'origin',
               ARRAY(SELECT DISTINCT wallet_id FROM cyclos_user_sync_entry e
                      WHERE e.plan_id = p.id AND e.wallet_id IS NOT NULL ORDER BY wallet_id)
          FROM cyclos_user_sync p
    """)
    settings = {row[0]: row for row in definitions}
    for pid, cid, origin, wallets in cr.fetchall():
        cr.execute("""
            UPDATE cyclos_user_sync SET mapping_id = %s, wallet_domain = %s,
                never_empty = %s, automatic = false, sequence = 10,
                wallet_limit = 50, drain = false WHERE id = %s
        """, (settings[cid][2], repr([('id', 'in', wallets)]), settings[cid][4], pid))
        cr.execute("UPDATE cyclos_user_sync_entry SET automatic = %s WHERE plan_id = %s",
                   (origin == "automatic", pid))
    ## The current model has no plan state: only a database that has one needs it set.
    if column_exists(cr, "cyclos_user_sync", "state"):
        cr.execute("UPDATE cyclos_user_sync SET state = 'draft'")
    cr.execute("UPDATE cyclos_user_sync_line SET source_plan_id = plan_id WHERE source_plan_id IS NULL")
    cr.execute("ALTER TABLE cyclos_user_sync ALTER COLUMN mapping_id SET NOT NULL")
    env.invalidate_all()
    Plan = env["cyclos.user.sync"]._workflow()
    Plan.create([dict(currency_id=cid, name=name, mapping_id=mapping, wallet_domain=domain,
                      never_empty=never, automatic=auto, drain=True)
                 for cid, name, mapping, domain, never, auto in definitions])
    Wallet = env["res.partner.backend"]
    wallets = Wallet.search([("type", "=", "cyclos")])
    env.add_to_compute(Wallet._fields["cyclos_user_values"], wallets)
    env.flush_all()
