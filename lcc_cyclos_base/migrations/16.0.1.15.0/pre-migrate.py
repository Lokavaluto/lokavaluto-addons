def migrate(cr, version):
    cr.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass('cyclos_user_sync') AND attname = 'origin' AND NOT attisdropped)
            THEN
                ALTER TABLE cyclos_user_sync
                    ALTER COLUMN origin DROP NOT NULL,
                    DROP CONSTRAINT IF EXISTS cyclos_user_sync_automatic_export_only;
                ALTER TABLE cyclos_user_sync ADD COLUMN IF NOT EXISTS mapping_id integer;
                UPDATE cyclos_user_sync p SET mapping_id = c.cyclos_user_mapping_id
                  FROM res_alt_currency c WHERE p.currency_id = c.id AND p.mapping_id IS NULL;
            END IF;
        END $$
    """)
