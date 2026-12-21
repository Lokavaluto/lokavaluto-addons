import logging

_logger = logging.getLogger(__name__)

# The columns of a wallet that the rename must leave exactly as they were:
# who owns it, in which currency, how it is named and the keys it holds. The
# other columns may change during the same upgrade (columns added by later
# releases, values computed again, status refreshed by reloaded data), so
# they are not compared. Keep in step with tests/migration/wallet_rename.py.
PRESERVED_COLUMNS = [
    "id", "partner_id", "alt_currency_id", "name", "active", "type",
    "create_date", "create_uid", "comchain_id", "comchain_wallet",
    "comchain_wallet_pwd", "cyclos_id",
]

# A wallet is lost, or one of its preserved columns changed. A wallet added
# by the upgrade is not a loss.
WALLET_DATA_QUERY = """
    SELECT 1 FROM wallet_rename_rows b
    LEFT JOIN res_wallet w ON w.id = b.id
    WHERE w.id IS NULL OR (
        SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(b.data) e
        WHERE e.key = ANY(%(columns)s)
    ) IS DISTINCT FROM (
        SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(to_jsonb(w)) e
        WHERE e.key = ANY(%(columns)s) AND e.key IN (SELECT jsonb_object_keys(b.data))
    )
    LIMIT 1
"""


def migrate(cr, version):
    checks = (
        ("wallet data", WALLET_DATA_QUERY),
        ("model identity", "SELECT 1 FROM wallet_rename_model b FULL JOIN (SELECT id FROM ir_model WHERE model = 'res.wallet') m USING (id) WHERE b.id IS NULL OR m.id IS NULL"),
        ("field identities", "SELECT 1 FROM wallet_rename_fields b LEFT JOIN ir_model_fields f ON f.id = b.id AND f.model = 'res.wallet' AND f.name = b.name WHERE f.id IS NULL LIMIT 1"),
        ("wallet tags", "SELECT 1 FROM ((SELECT res_partner_backend_id, wallet_tag_id FROM wallet_rename_tags EXCEPT SELECT res_wallet_id, wallet_tag_id FROM res_wallet_wallet_tag_rel) UNION ALL (SELECT res_wallet_id, wallet_tag_id FROM res_wallet_wallet_tag_rel EXCEPT SELECT res_partner_backend_id, wallet_tag_id FROM wallet_rename_tags)) diff LIMIT 1"),
        ("old model metadata", "SELECT 1 FROM ir_model WHERE model = 'res.partner.backend' UNION ALL SELECT 1 FROM ir_model_fields WHERE model = 'res.partner.backend' OR relation = 'res.partner.backend' LIMIT 1"),
    )
    for label, query in checks:
        cr.execute(query, {"columns": PRESERVED_COLUMNS})
        if cr.fetchone():
            raise RuntimeError("Wallet rename failed preservation check: %s" % label)
    cr.execute("DROP TABLE wallet_rename_rows, wallet_rename_model, wallet_rename_fields, wallet_rename_tags")
    _logger.info("Wallet rename verified: wallets, model/field identities and tags preserved")
