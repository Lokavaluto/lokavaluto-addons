from odoo import Command
from odoo.exceptions import AccessDenied

from odoo.addons.lcc_lokavaluto_app_connection.datamodel.account_info import (
    AccountSearchInfo,
)
from odoo.addons.lcc_lokavaluto_app_connection.datamodel.partner_info import (
    PartnerValidateCreditRequest,
)
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

from ..datamodel.comchain import (
    ComchainActivateInfo,
    ComchainActivateList,
    ComchainDiscardInfo,
    ComchainDiscardList,
)
from .common import ComchainTestCase

BACKEND_KEY = "comchain:testcomchain"


class TestAdminEndpoints(ComchainTestCase):
    """Wallet administration endpoints check the caller's Odoo group first.

    Their writes already required these groups (access rights); the
    endpoints now refuse other callers before doing anything.
    """

    def _user(self, login, addr, *group_xmlids, **wallet_vals):
        member = self._make_user_and_wallet(login, addr=addr, **wallet_vals)
        member.user.write(
            {
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ]
            }
        )
        return member

    def _service(self, member, usage):
        as_new_request(self.env)
        collection = (
            self.env["lokavaluto.private.services"].with_user(member.user).browse(1)
        )
        with collection.work_on("res.partner.backend") as work:
            return work.component(usage=usage)

    def _calls(self, caller, pending, credit_request):
        comchain = self._service(caller, "comchain")
        partner = self._service(caller, "partner")
        recipient_id = pending.user.partner_id.id
        return {
            "activate": lambda: comchain.activate(
                ComchainActivateList(
                    accounts=[
                        ComchainActivateInfo(
                            address=pending.wallet.comchain_id,
                            type=0,
                            credit_min=0,
                            credit_max=0,
                            recipient_id=recipient_id,
                        )
                    ]
                )
            ),
            "discard": lambda: comchain.discard(
                ComchainDiscardList(
                    accounts=[
                        ComchainDiscardInfo(
                            address=pending.wallet.comchain_id,
                            recipient_id=recipient_id,
                        )
                    ]
                )
            ),
            "validate-credit-request": lambda: partner.validate_credit_requests(
                PartnerValidateCreditRequest(ids=[credit_request.id])
            ),
            "pending-wallets": lambda: partner.pending_wallets(
                AccountSearchInfo(backend_keys=[BACKEND_KEY])
            ),
        }

    def _pending_member(self):
        return self._user(
            "pending",
            "0xpend",
            "base.group_portal",
            comchain_id="0xpend",
            comchain_status="pending",
        )

    def _pending_credit_request(self, member):
        return self.env["credit.request"].create(
            {
                "wallet_id": member.wallet.id,
                "amount": 10,
                "state": "pending",
                "no_order": True,
            }
        )

    def test_members_cannot_use_admin_endpoints(self):
        """Even holders of a comchain admin wallet: they lack the group."""
        pending = self._pending_member()
        credit_request = self._pending_credit_request(pending)
        callers = {
            "member": self._user("member", "0xm", "base.group_portal"),
            "comchain admin": self._user(
                "cadmin", "0xad", "base.group_portal", comchain_type="2"
            ),
            "internal": self._user("internal", "0xi", "base.group_user"),
        }
        for label, caller in callers.items():
            for endpoint, call in self._calls(caller, pending, credit_request).items():
                with self.subTest(caller=label, endpoint=endpoint):
                    with self.assertRaises(AccessDenied):
                        call()
        self.assertEqual(pending.wallet.comchain_status, "pending")
        self.assertTrue(pending.wallet.active)
        self.assertEqual(credit_request.state, "pending")

    def test_accounts_manager_handles_pending_wallets(self):
        manager = self._user(
            "manager",
            "0xmgr",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
        )
        pending = self._pending_member()
        calls = self._calls(manager, pending, self.env["credit.request"])
        listed = calls["pending-wallets"]()
        self.assertEqual(
            [row["id"] for row in listed["rows"]], [pending.user.partner_id.id]
        )
        calls["activate"]()
        self.assertEqual(pending.wallet.comchain_status, "active")
        calls["discard"]()
        self.assertFalse(pending.wallet.active)

    def test_full_manager_validates_credit_request(self):
        full = self._user(
            "full",
            "0xfull",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_full_manager",
        )
        pending = self._pending_member()
        credit_request = self._pending_credit_request(pending)
        self._calls(full, pending, credit_request)["validate-credit-request"]()
        self.assertEqual(credit_request.state, "done")
