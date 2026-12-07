from unittest.mock import Mock, patch

from odoo import Command
from odoo.exceptions import AccessDenied, AccessError, MissingError
from odoo.tests import tagged

from odoo.addons.component.tests.common import TransactionComponentCase

from ..datamodel.partner_info import PartnerReconversions, PartnerValidateCreditRequest
from .common import as_new_request

## What the API answers when a request is out of the caller's reach.
REFUSED = (AccessDenied, AccessError, MissingError)


## Post-install: run once every wallet backend and its record rules are loaded.
@tagged("post_install", "-at_install")
class TestPortalRequestsAccess(TransactionComponentCase):
    """A portal user only reads their own credit and debit requests, and
    the recurrent payment contracts of their own wallets."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].set_param(
            "auth_signup.invitation_scope", "b2c"
        )
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Requests access test currency",
                "ident": "requests-access-test",
                "engine": "foo",
                "currency_unit_product_id": product.id,
            }
        )

    ## Helpers

    def _signup(self, login):
        return self.env["res.users"]._signup_create_user(
            {
                "name": login.capitalize(),
                "login": f"{login}@signup.example",
                "email": f"{login}@signup.example",
            }
        )

    def _member(self, login):
        user = self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"{login}@member.example",
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            }
        )
        wallet = self.env["res.partner.backend"].create(
            {
                "name": f"foo:{login}",
                "alt_currency_id": self.currency.id,
                "partner_id": user.partner_id.id,
                "ident": login,
            }
        )
        return user, wallet

    def _credit_request(self, wallet, **vals):
        return self.env["credit.request"].create(
            {"wallet_id": wallet.id, "amount": 10, **vals}
        )

    def _debit_request(self, wallet, transaction_id):
        return self.env["debit.request"].create(
            {
                "wallet_id": wallet.id,
                "amount": 10,
                "transaction_id": transaction_id,
                "backend_ident": self.currency.uri,
            }
        )

    def _contract(self, creator_wallet, sender_wallet, receiver_wallet):
        return self.env["payment.request.recurrent.contract"].create(
            {
                "creator_wallet_id": creator_wallet.id,
                "sender_wallet_id": sender_wallet.id,
                "receiver_wallet_id": receiver_wallet.id,
                "alt_currency_id": self.currency.id,
                "amount": 30,
                "date_start": "2026-01-01",
                "message": "monthly fee",
            }
        )

    def _partner_service(self, user):
        as_new_request(self.env)
        collection = self.env["lokavaluto.private.services"].with_user(user).browse(1)
        with collection.work_on("res.partner.backend") as work:
            return work.component(usage="partner")

    def _assert_refused(self, call):
        try:
            call()
        except REFUSED:
            return
        self.fail("The call was accepted")

    ## What a portal user must not do

    def test_portal_cannot_read_other_members_requests(self):
        _alice, wallet = self._member("alice")
        requests = [
            self._credit_request(wallet, no_order=True),
            self._debit_request(wallet, "0xa11ce"),
        ]
        attacker = self._signup("mallory")
        as_new_request(self.env)
        for request in requests:
            with self.subTest(model=request._name):
                Model = self.env[request._name].with_user(attacker)
                self.assertFalse(Model.search([("id", "=", request.id)]))
                with self.assertRaises(AccessError):
                    request.with_user(attacker).read(["amount", "partner_id"])

    def test_portal_cannot_read_other_members_contracts(self):
        _alice, alice_wallet = self._member("alice")
        _bob, bob_wallet = self._member("bob")
        contract = self._contract(alice_wallet, bob_wallet, alice_wallet)
        attacker = self._signup("mallory")
        as_new_request(self.env)
        Contract = self.env[contract._name].with_user(attacker)
        self.assertFalse(Contract.search([("id", "=", contract.id)]))
        with self.assertRaises(AccessError):
            contract.with_user(attacker).read(["amount", "message"])

    def test_portal_cannot_validate_out_of_reach_credit_request(self):
        """Refused, never a silent no-op reported as a success."""
        _alice, wallet = self._member("alice")
        request = self._credit_request(wallet, no_order=True, state="pending")
        attacker = self._signup("mallory")
        service = self._partner_service(attacker)
        self._assert_refused(
            lambda: service.validate_credit_requests(
                PartnerValidateCreditRequest(ids=[request.id])
            )
        )
        self.assertEqual(request.state, "pending")

    ## What a portal member still does

    def test_portal_reads_own_requests(self):
        alice, wallet = self._member("alice")
        _bob, bob_wallet = self._member("bob")
        own = [
            self._credit_request(wallet, no_order=True),
            ## A top-up Alice asked for on another wallet.
            self._credit_request(
                bob_wallet, no_order=True, requester_id=alice.partner_id.id
            ),
            self._debit_request(wallet, "0xa11ce"),
        ]
        as_new_request(self.env)
        for request in own:
            with self.subTest(model=request._name, wallet=request.wallet_id.ident):
                rows = request.with_user(alice).read(["amount"])
                self.assertEqual(rows[0]["amount"], 10)

    def test_portal_reads_contracts_of_own_wallets(self):
        alice, alice_wallet = self._member("alice")
        bob, bob_wallet = self._member("bob")
        carol, carol_wallet = self._member("carol")
        contract = self._contract(alice_wallet, bob_wallet, carol_wallet)
        as_new_request(self.env)
        for role, user in (("creator", alice), ("sender", bob), ("receiver", carol)):
            with self.subTest(role=role):
                rows = contract.with_user(user).read(["message"])
                self.assertEqual(rows[0]["message"], "monthly fee")

    def test_portal_removes_own_pending_topup(self):
        alice, wallet = self._member("alice")
        request = self._credit_request(wallet, requester_id=alice.partner_id.id)
        order = request.order_id
        with patch(
            "odoo.addons.lcc_lokavaluto_app_connection.services"
            ".partner_services.request",
            Mock(params={"order_id": order.id}),
        ):
            self.assertTrue(self._partner_service(alice).remove_pending_topup())
        self.assertFalse(request.exists())

    def test_portal_gets_reconversion_status_of_transactions(self):
        """Statuses of the transactions shown in a wallet history, whoever
        owns the debit request (e.g. reconversions received by the safe)."""
        alice, _wallet = self._member("alice")
        _bob, bob_wallet = self._member("bob")
        debit = self._debit_request(bob_wallet, "0xb0b")
        tx_uri = f"{self.currency.uri}/tx/0xb0b"
        result = self._partner_service(alice).reconversions(
            PartnerReconversions(transactions=[tx_uri])
        )
        self.assertEqual(result, {tx_uri: debit.state})
