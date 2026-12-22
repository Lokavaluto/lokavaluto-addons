from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Derive manual plan state without changing the existing attempts."""
    ## The current model has no plan state: only a database that has one needs it derived.
    if not column_exists(cr, "cyclos_user_sync", "state"):
        return
    cr.execute("""
        WITH outcomes AS (
            SELECT plan_id,
                   bool_or(state IN ('queued', 'sending')) AS applying,
                   bool_or(state IN ('pending', 'ready')) AS unprocessed,
                   bool_or(state IN ('applied', 'partial', 'uncertain')
                           OR accepted_count > 0 OR written_count > 0) AS processed
              FROM cyclos_user_sync_entry GROUP BY plan_id
        )
        UPDATE cyclos_user_sync AS plan
           SET state = CASE WHEN outcomes.applying THEN 'applying'
                            WHEN outcomes.unprocessed THEN 'draft'
                            WHEN outcomes.processed THEN 'done'
                            ELSE 'draft' END
          FROM outcomes
         WHERE outcomes.plan_id = plan.id AND NOT COALESCE(plan.automatic, false)
    """)
