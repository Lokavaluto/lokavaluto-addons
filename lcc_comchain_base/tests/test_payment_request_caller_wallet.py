from datetime import date
from unittest.mock import patch

from marshmallow import EXCLUDE

from odoo import Command
from odoo.exceptions import AccessDenied, ValidationError

import odoo.addons.lcc_lokavaluto_app_connection.services as svc
from odoo.addons.lcc_lokavaluto_app_connection.datamodel.payment_request_info import (
    ListPaymentRequestsParams,
    UpdatePaymentRequestParams,
)
from odoo.addons.lcc_lokavaluto_app_connection.datamodel.payment_request_recurrent_contract_info import (
    DeletePaymentRequestRecurrentContractsParams,
    ListPaymentRequestRecurrentContractsParams,
)
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

from .common import ComchainTestCase

CURRENCY = "comchain://testcomchain"


class TestPaymentRequestCallerWallet(ComchainTestCase):
    """Payment request endpoints act on the caller's wallet: the one the
    ``X-Lokapi-Caller-User-Uri`` header authenticates.

    They take no target wallet.  Clients written when they did still send
    ``wallet_uri`` and ``currency_uri``: these are ignored.
    """

    def setUp(self):
        super().setUp()
        self.alice = self._member("alice", "0xa11ce")
        self.bob = self._member("bob", "0xb0b")
        self.mallory = self._member("mallory", "0x666")

    ## Helpers

    def _member(self, login, addr):
        member = self._make_user_and_wallet(login, addr=addr)
        member.user.write(
            {"groups_id": [Command.set([self.env.ref("base.group_portal").id])]}
        )
        return member

    def _call(self, caller, usage, method, datamodel, **params):
        """Call an endpoint as *caller*, with *params* as sent over HTTP."""
        as_new_request(self.env)
        collection = (
            self.env["lokavaluto.private.services"].with_user(caller.user).browse(1)
        )
        with collection.work_on("res.partner.backend") as work:
            service = work.component(usage=usage)
            ## As base_rest loads request parameters: unknown ones are dropped.
            loaded = datamodel.load(params, unknown=EXCLUDE)
            with patch.object(svc, "request", self._mock_request(caller)):
                return getattr(service, method)(loaded)

    def _list_requests(self, caller, **params):
        return self._call(
            caller,
            "payment_request",
            "list_payment_requests",
            ListPaymentRequestsParams,
            **params,
        )

    def _update_request(self, caller, request, status, **params):
        return self._call(
            caller,
            "payment_request",
            "update_payment_request",
            UpdatePaymentRequestParams,
            payment_request_id=request.id,
            status=status,
            message="tx-or-reason",
            **params,
        )

    def _list_contracts(self, caller, **params):
        return self._call(
            caller,
            "payment_request_recurrent_contract",
            "list_payment_request_recurrent_contracts",
            ListPaymentRequestRecurrentContractsParams,
            **params,
        )

    def _delete_contracts(self, caller, contracts, **params):
        return self._call(
            caller,
            "payment_request_recurrent_contract",
            "delete_payment_request_recurrent_contracts",
            DeletePaymentRequestRecurrentContractsParams,
            payment_request_ids=contracts.ids,
            **params,
        )

    def _target(self, member):
        """What an old client sends to name the wallet to act on."""
        return {"wallet_uri": member.wallet.uri, "currency_uri": CURRENCY}

    def _wallets(self, creator, sender, receiver):
        return {
            "creator_wallet_id": creator.wallet.id,
            "alt_currency_id": self.comchain_currency.id,
            "sender_wallet_id": sender.wallet.id,
            "receiver_wallet_id": receiver.wallet.id,
        }

    def _alice_asks_bob(self):
        """A payment request of Alice, to be paid by Bob."""
        return self.env["payment.request"].create(
            {**self._wallets(self.alice, self.bob, self.alice), "amount": 12}
        )

    def _alice_contract_with_bob(self):
        return self.env["payment.request.recurrent.contract"].create(
            {
                **self._wallets(self.alice, self.bob, self.alice),
                "amount": 30,
                "date_start": date.today(),
            }
        )

    ## What a member must not do with the wallet of another

    def test_member_cannot_list_payment_requests_of_another_wallet(self):
        self._alice_asks_bob()
        listed = self._list_requests(self.mallory, **self._target(self.alice))
        self.assertEqual(listed, [])

    def test_member_cannot_list_contracts_of_another_wallet(self):
        self._alice_contract_with_bob()
        listed = self._list_contracts(self.mallory, **self._target(self.alice))
        self.assertEqual(listed, [])

    def test_member_cannot_delete_contract_of_another_wallet(self):
        contract = self._alice_contract_with_bob()
        with self.assertRaises(ValidationError):
            self._delete_contracts(self.mallory, contract, **self._target(self.alice))
        self.assertTrue(contract.exists())

    def test_member_cannot_update_payment_request_of_other_wallets(self):
        request = self._alice_asks_bob()
        for status, wallet_owner in (("paid", self.bob), ("cancelled", self.alice)):
            with self.subTest(status=status):
                with self.assertRaises(ValidationError):
                    self._update_request(
                        self.mallory, request, status, **self._target(wallet_owner)
                    )
        self.assertEqual(request.state, "open")

    def test_member_cannot_call_with_the_wallet_of_another_member(self):
        """The header itself must name a wallet of the user."""
        impostor = self._member("impostor", "0x1337")
        impostor.user_uri = self.alice.user_uri
        with self.assertRaises(AccessDenied):
            self._list_requests(impostor)

    ## What a member does with their own wallet

    def test_member_lists_own_payment_requests(self):
        request = self._alice_asks_bob()
        for label, caller in (("creator", self.alice), ("sender", self.bob)):
            with self.subTest(caller=label):
                ## Without a target, and with the one old clients send.
                for params in ({}, self._target(caller)):
                    listed = self._list_requests(caller, **params)
                    self.assertEqual([row["id"] for row in listed], [request.id])

    def test_sender_marks_payment_request_as_paid(self):
        request = self._alice_asks_bob()
        self._update_request(self.bob, request, "paid")
        self.assertEqual(request.state, "paid")

    def test_creator_lists_and_deletes_own_contract(self):
        contract = self._alice_contract_with_bob()
        listed = self._list_contracts(self.alice)
        self.assertEqual([row["id"] for row in listed], [contract.id])
        self.assertTrue(self._delete_contracts(self.alice, contract))
        self.assertFalse(contract.exists())
