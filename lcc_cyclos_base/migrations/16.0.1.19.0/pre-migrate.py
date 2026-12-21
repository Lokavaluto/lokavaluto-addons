from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Preserve the old display name before making plan names mandatory."""
    if column_exists(cr, "cyclos_user_sync", "name"):
        cr.execute("""
            UPDATE cyclos_user_sync SET name = 'Plan #' || id
             WHERE name IS NULL OR btrim(name) = ''
        """)
