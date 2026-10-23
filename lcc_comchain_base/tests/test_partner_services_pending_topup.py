from unittest.mock import patch

from minimock import Mock

import odoo.addons.lcc_lokavaluto_app_connection.services.partner_services as ps

from .common import ComchainTestCase


class TestPartnerServicesPendingTopup(ComchainTestCase):
    """Pending top-ups of a user with two wallets in one currency."""

    def setUp(self):
        super().setUp()
        self.user = self._make_users("alice")
        self.wallet_a = self._make_comchain_wallet(self.user, addr="aaaaaaaaaaaa")
        self.wallet_b = self._make_comchain_wallet(self.user, addr="bbbbbbbbbbbb")
        self.topup_b = self.env["credit.request"].create(
            {"wallet_id": self.wallet_b.id, "amount": 20.0, "state": "open"}
        )

    def _pending_topup(self, backend_keys):
        collection = (
            self.env["lokavaluto.private.services"].with_user(self.user).browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage="partner")
            mock_request = Mock("request", params={"backend_keys": backend_keys})
            with patch.object(ps, "request", mock_request):
                return service.pending_topup()

    def test_wallet_key_gives_only_that_wallet_pending_topups(self):
        self.assertEqual(self._pending_topup(["comchain:aaaaaaaaaaaa"]), [])

        [topup] = self._pending_topup(["comchain:bbbbbbbbbbbb"])

        self.assertEqual(topup["credit_id"], self.topup_b.id)

    def test_wallet_key_of_another_user_gives_nothing(self):
        other = self._make_users("bob")
        self._make_comchain_wallet(other, addr="cccccccccccc")

        self.assertEqual(self._pending_topup(["comchain:cccccccccccc"]), [])

    def test_currency_key_gives_the_currency_pending_topups(self):
        topup_a = self.env["credit.request"].create(
            {"wallet_id": self.wallet_a.id, "amount": 15.0, "state": "open"}
        )

        topups = self._pending_topup(["comchain:testcomchain"])

        self.assertCountEqual(
            [topup["credit_id"] for topup in topups], [topup_a.id, self.topup_b.id]
        )
