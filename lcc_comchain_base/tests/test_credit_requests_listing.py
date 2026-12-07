from odoo import Command

from odoo.addons.lcc_lokavaluto_app_connection.datamodel.partner_info import (
    PartnerCreditRequestsGetParam,
)
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

from .common import ComchainTestCase


class TestCreditRequestsListing(ComchainTestCase):
    """``GET /partner/credit-requests`` lists the pending top-ups of a
    currency to those who may validate them only."""

    def _member(self, login, addr, **kw):
        member = self._make_user_and_wallet(login, addr=addr, **kw)
        member.user.write(
            {"groups_id": [Command.set([self.env.ref("base.group_portal").id])]}
        )
        return member

    def _pending_credit_request(self, member):
        return self.env["credit.request"].create(
            {
                "wallet_id": member.wallet.id,
                "amount": 10,
                "state": "pending",
                "no_order": True,
            }
        )

    def _list_credit_requests(self, member):
        as_new_request(self.env)
        collection = (
            self.env["lokavaluto.private.services"].with_user(member.user).browse(1)
        )
        with collection.work_on("res.partner.backend") as work:
            return work.component(usage="partner").credit_requests(
                PartnerCreditRequestsGetParam(backend_keys=["comchain:testcomchain"])
            )

    def test_member_lists_no_credit_request(self):
        self._pending_credit_request(self._member("alice", "0xa11ce"))
        mallory = self._member("mallory", "0x666")
        self.assertEqual(self._list_credit_requests(mallory), [])

    def test_wallet_admin_lists_pending_credit_requests(self):
        request = self._pending_credit_request(self._member("alice", "0xa11ce"))
        admin = self._member("walletadmin", "0xad", comchain_type="2")
        self.assertEqual(
            [row["credit_id"] for row in self._list_credit_requests(admin)],
            [request.id],
        )
