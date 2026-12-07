from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import (
    PortalPartnerAccessTestMixin,
)


class TestComchainPortalPartnerAccess(
    PortalPartnerAccessTestMixin, TransactionComponentCase
):
    wallet_type = "comchain"
    identifier_field = "comchain_id"
    status_field = "comchain_status"
    legacy_version = "16.0.1.3.2"
    migration_version = "16.0.1.3.3"
