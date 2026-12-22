def migrate(cr, version):
    """Move legacy rows in place before Odoo initializes the required field."""
    cr.execute("""
        CREATE TABLE IF NOT EXISTS cyclos_user_mapping (
            id serial PRIMARY KEY,
            name varchar NOT NULL,
            currency_id integer NOT NULL,
            create_uid integer,
            write_uid integer,
            create_date timestamp without time zone,
            write_date timestamp without time zone
        );
        ALTER TABLE res_alt_currency ADD COLUMN IF NOT EXISTS cyclos_user_mapping_id integer;
        SELECT to_regclass('res_alt_currency_cyclos_user_field')
    """)
    has_lines = bool(cr.fetchone()[0])
    if has_lines:
        cr.execute("""
            ALTER TABLE res_alt_currency_cyclos_user_field
                ADD COLUMN IF NOT EXISTS mapping_id integer,
                ALTER COLUMN currency_id DROP NOT NULL
        """)
    cr.execute("""
        WITH mappings AS (
            INSERT INTO cyclos_user_mapping (name, currency_id, create_uid, write_uid,
                                             create_date, write_date)
            SELECT COALESCE(NULLIF(name, ''), NULLIF(ident, ''), id::text), id,
                   1, 1, now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC'
              FROM res_alt_currency
             WHERE engine = 'cyclos' AND cyclos_user_mapping_id IS NULL
            RETURNING id, currency_id
        )
        UPDATE res_alt_currency c SET cyclos_user_mapping_id = m.id
          FROM mappings m WHERE c.id = m.currency_id
    """)
    if has_lines:
        cr.execute("""
            UPDATE res_alt_currency_cyclos_user_field l SET mapping_id = c.cyclos_user_mapping_id
              FROM res_alt_currency c
             WHERE l.currency_id = c.id AND l.mapping_id IS NULL
               AND c.cyclos_user_mapping_id IS NOT NULL;

            -- A currency switched away from Cyclos may still own legacy lines.
            -- Keep them in a dormant mapping without electing it.
            WITH dormant AS (
                INSERT INTO cyclos_user_mapping (name, currency_id, create_uid, write_uid,
                                                 create_date, write_date)
                SELECT COALESCE(NULLIF(c.name, ''), NULLIF(c.ident, ''), c.id::text), c.id,
                       1, 1, now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC'
                  FROM res_alt_currency c
                 WHERE c.engine != 'cyclos' AND EXISTS (
                       SELECT 1 FROM res_alt_currency_cyclos_user_field l
                        WHERE l.currency_id = c.id AND l.mapping_id IS NULL)
                RETURNING id, currency_id
            )
            UPDATE res_alt_currency_cyclos_user_field l SET mapping_id = d.id
              FROM dormant d WHERE l.currency_id = d.currency_id AND l.mapping_id IS NULL;

            ALTER TABLE res_alt_currency_cyclos_user_field ALTER COLUMN mapping_id SET NOT NULL
        """)
