def migrate(cr, version):
    """Discard old previews, not attempts. Never replay a send during upgrade."""
    cr.execute("""
        DELETE FROM cyclos_user_sync_entry
         WHERE state IN ('pending', 'ready', 'queued', 'stale')
            OR (state = 'applied' AND COALESCE(written_count, 0) = 0
                AND (requests IS NULL OR requests::jsonb IN ('[]', 'null', 'false', '{}')))
    """)
    cr.execute("UPDATE cyclos_user_sync_entry SET state = 'uncertain' WHERE state = 'sending'")
    cr.execute("ALTER TABLE cyclos_user_sync_entry DROP COLUMN IF EXISTS address_enabled_fields")
    cr.execute("""
        ALTER TABLE cyclos_user_sync
            DROP COLUMN IF EXISTS state,
            DROP COLUMN IF EXISTS import_notes,
            DROP COLUMN IF EXISTS queued_by_id,
            DROP COLUMN IF EXISTS build_company_ids,
            DROP COLUMN IF EXISTS apply_company_ids,
            DROP COLUMN IF EXISTS total_count,
            DROP COLUMN IF EXISTS built_count,
            DROP COLUMN IF EXISTS applied_count
    """)
