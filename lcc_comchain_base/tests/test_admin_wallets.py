from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessDenied, UserError
import odoo.addons.lcc_lokavaluto_app_connection.services as svc
from .common import ComchainTestCase


class TestAdminWallets(ComchainTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self._make_user_and_wallet("issuer", addr="0xa", comchain_type="2")
        self.personal = self._make_comchain_wallet(self.admin.user, addr="0xaa")
        self.beneficiary = self._make_user_and_wallet("beneficiary", addr="0xb")
        self.pending_wallet = self._make_comchain_wallet(
            self.beneficiary.user, addr="0xbb", comchain_status="pending")
        self.credit = self.env["credit.request"].create({
            "wallet_id": self.beneficiary.wallet.id, "amount": 12,
            "state": "pending", "no_order": True,
        })

    def _grant_back_office(self):
        """The legacy routes are open to the back-office groups only."""
        self.admin.user.groups_id |= self.env.ref(
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager"
        ) | self.env.ref("lcc_lokavaluto_app_connection.group_wallet_full_manager")

    def _service(self, usage, user=None):
        collection = self.env["lokavaluto.private.services"].with_user(user or self.admin.user).browse(1)
        with collection.work_on("res.wallet") as work:
            return work.component(usage=usage)

    def _call(self, usage, method, *args, caller=None):
        caller = caller or self.admin
        feature = "credit-request/0" if usage == "credit-request" else "wallet/0"
        with patch.object(svc, "request", self._mock_request(caller, feature)):
            return getattr(self._service(usage, caller.user), method)(*args)

    def _params(self, **kw):
        return SimpleNamespace(backend_keys=["comchain:testcomchain"],
                               offset=0, limit=30, order="name", **kw)

    def test_pending_lists_only_pending_wallet_of_partner(self):
        self._grant_back_office()
        result = self._call("wallet", "pending", self._params())
        wallets = [ident for row in result["rows"]
                   for idents in row["monujo_backends"].values() for ident in idents]
        self.assertIn(self.pending_wallet.ident, wallets)
        self.assertNotIn(self.beneficiary.wallet.ident, wallets)
        legacy = self._service("partner").pending_wallets(self._params())
        self.assertEqual(result, legacy)

    def test_personal_wallet_cannot_borrow_sibling_admin_rights(self):
        caller = SimpleNamespace(user=self.admin.user, user_uri=self._user_uri("0xaa"))
        with self.assertRaises(AccessDenied):
            self._call("wallet", "pending", self._params(), caller=caller)
        with self.assertRaises(AccessDenied):
            self._call("credit-request", "pending", caller=caller)

    def test_legacy_endpoints_refuse_non_admin(self):
        service = self._service("partner", self.beneficiary.user)
        for method, params in [
            ("pending_wallets", self._params()),
            ("validate_credit_requests", SimpleNamespace(ids=[self.credit.id])),
        ]:
            with self.subTest(method=method), self.assertRaises(AccessDenied):
                getattr(service, method)(params)
        self.assertEqual(self.credit.state, "pending")
        # The listing leaves out the currencies the caller may not validate.
        self.assertEqual(service.credit_requests(self._params()), [])

    def test_credit_records_exact_issuer_and_hash_and_accepts_retry(self):
        pending = self._call("credit-request", "pending")
        self.assertEqual([row["credit_id"] for row in pending], [self.credit.id])
        params = SimpleNamespace(ids=[self.credit.id], transaction_hash="0x123")
        self.assertTrue(self._call("credit-request", "validate", params))
        self.assertEqual(self.credit.issuer_wallet_id, self.admin.wallet)
        self.assertEqual(self.credit.transaction_data, "0x123")
        self.assertEqual(self.credit.state, "done")
        self.assertTrue(self._call("credit-request", "validate", params))
        with self.assertRaises(UserError):
            self._call("credit-request", "validate", SimpleNamespace(
                ids=[self.credit.id], transaction_hash="different"))

    def test_credit_refuses_wrong_currency_missing_id_and_unpaid(self):
        other = self.comchain_currency.copy({"ident": "other", "name": "Other"})
        wallet = self._make_comchain_wallet(self.beneficiary.user, addr="0xc", alt_currency_id=other.id)
        foreign = self.env["credit.request"].create({
            "wallet_id": wallet.id, "amount": 5, "state": "pending", "no_order": True})
        with self.assertRaises(AccessDenied):
            self._call("credit-request", "validate", SimpleNamespace(
                ids=[foreign.id], transaction_hash="0x123"))
        with self.assertRaises(AccessDenied):
            self._call("credit-request", "validate", SimpleNamespace(
                ids=[self.credit.id, 99999999], transaction_hash="0x123"))
        self.credit.state = "open"
        with self.assertRaises(UserError):
            self._call("credit-request", "validate", SimpleNamespace(
                ids=[self.credit.id], transaction_hash="0x123"))

    def _fail_credit(self, error_message="No Odoo wallet."):
        """Leave the credit request as a failed automatic credit does."""
        self.credit.write({"state": "error", "error_message": error_message})

    def _in_error(self):
        return self._call("credit-request", "in_error")

    def test_in_error_lists_failed_credits_with_their_reason(self):
        self.assertEqual(self._in_error(), [])
        self._fail_credit()
        self.assertEqual(self._call("credit-request", "pending"), [])
        rows = self._in_error()
        self.assertEqual(
            [(row["credit_id"], row["state"], row["error_message"]) for row in rows],
            [(self.credit.id, "error", "No Odoo wallet.")],
        )

    def test_in_error_refuses_other_currencies_and_callers(self):
        self._fail_credit()
        other = self.comchain_currency.copy({"ident": "other", "name": "Other"})
        wallet = self._make_comchain_wallet(self.beneficiary.user, addr="0xc", alt_currency_id=other.id)
        self.env["credit.request"].create({
            "wallet_id": wallet.id, "amount": 5, "state": "error", "no_order": True})
        self.assertEqual([row["credit_id"] for row in self._in_error()], [self.credit.id])
        personal = SimpleNamespace(user=self.admin.user, user_uri=self._user_uri("0xaa"))
        with self.assertRaises(AccessDenied):
            self._call("credit-request", "in_error", caller=personal)

    def test_discard_targets_pending_wallet_only(self):
        self._call("wallet", "discard", self.pending_wallet.ident)
        self.assertFalse(self.pending_wallet.active)
        self.assertTrue(self.beneficiary.wallet.active)
        with self.assertRaises(AccessDenied):
            self._call("wallet", "discard", self.beneficiary.wallet.ident)

    def test_cannot_use_another_users_issuer(self):
        caller = SimpleNamespace(user=self.beneficiary.user, user_uri=self.admin.user_uri)
        with self.assertRaises(AccessDenied):
            self._call("credit-request", "pending", caller=caller)

    def test_legacy_admin_can_validate(self):
        self._grant_back_office()
        self.assertTrue(self._service("partner").validate_credit_requests(
            SimpleNamespace(ids=[self.credit.id])))
        self.assertEqual(self.credit.state, "done")
