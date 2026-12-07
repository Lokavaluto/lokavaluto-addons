from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import (
    PortalPartnerAccessTestMixin,
)


class TestCyclosPortalPartnerAccess(
    PortalPartnerAccessTestMixin, TransactionComponentCase
):
    wallet_type = "cyclos"
    identifier_field = "cyclos_id"
    status_field = "cyclos_status"
    legacy_version = "16.0.1.2.0"
    migration_version = "16.0.1.2.1"
