import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

from odoo import Command, api
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method

from odoo.addons.component.core import WorkContext
from odoo.addons.component.tests.common import TransactionComponentCase
from odoo.addons.lcc_lokavaluto_app_connection.tests.common import as_new_request

REQUESTS = "odoo.addons.lcc_cyclos_base.models.res_alt_currency.requests.request"


def cyclos_response(method, url, **kw):
    """Stand-in for the Cyclos server, answering what each call needs."""
    if url.endswith("/auth/session"):
        text = json.dumps({"sessionToken": "session-token"})
    elif url.endswith("/users"):
        text = json.dumps(
            {
                "user": {"id": "424242"},
                "status": "pending",
                "principals": [
                    {"type": {"internalName": "username"}, "value": "424242"}
                ],
            }
        )
    elif url.endswith("/status"):
        text = json.dumps({"status": "blocked"})
    else:
        text = json.dumps({})
    return Mock(text=text)


## What ``/web/dataset/call_kw`` answers for a private method (AccessError)
## or for a name that is not a method (AttributeError).
REFUSED = (AccessError, AttributeError)

class TestCyclosRemoteCalls(TransactionComponentCase):
    """Users reach Cyclos through the REST API and the wallet form only.

    The methods that call Cyclos as its administrator cannot be called
    remotely (``/web/dataset/call_kw``), and the wallet form buttons check
    the user's rights before calling Cyclos.
    """

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Remote calls test currency",
                "ident": "remote-calls-test",
                "engine": "cyclos",
                "currency_unit_product_id": product.id,
                "cyclos_server_url": "http://cyclos.invalid/api",
                "cyclos_server_login": "cyclos-admin",
                "cyclos_server_password": "cyclos-secret",
                "cyclos_web_url": "http://cyclos.invalid",
                "cyclos_group_rule_ids": [
                    Command.create({"name": "Members", "cyclos_group": "members"})
                ],
            }
        )

    ## Helpers

    def _user(self, login, *group_xmlids):
        return self.env["res.users"].create(
            {
                "name": login.capitalize(),
                "login": f"cyclos_remote_{login}",
                "groups_id": [
                    Command.set([self.env.ref(xmlid).id for xmlid in group_xmlids])
                ],
            }
        )

    def _member(self, login, cyclos_id, cyclos_status="active"):
        user = self._user(login, "base.group_portal")
        wallet = self.env["res.partner.backend"].create(
            {
                "name": f"cyclos:{cyclos_id}",
                "alt_currency_id": self.currency.id,
                "partner_id": user.partner_id.id,
                "ident": cyclos_id,
                "cyclos_id": cyclos_id,
                "cyclos_status": cyclos_status,
            }
        )
        return user, wallet

    def _new_member(self, login, cyclos_id):
        """A member whose wallet was just created by Odoo: they have not
        chosen their Cyclos password yet."""
        user, wallet = self._member(login, cyclos_id)
        user.partner_id.email = f"{login}@example.com"
        wallet.cyclos_login = login
        wallet.sudo().write(
            {"cyclos_initial_password": "Temporary1", "cyclos_password_pending": True}
        )
        return user, wallet

    def _remote_call(self, user, records, method, *args):
        """Call *method* on *records* as ``/web/dataset/call_kw`` does."""
        as_new_request(self.env)
        model = records.with_user(user).browse()
        get_public_method(model, method)
        return api.call_kw(model, method, [records.ids, *args], {})

    def _assert_refused(self, call):
        try:
            call()
        except REFUSED:
            return
        self.fail("The remote call was accepted")

    def _pending_credit_request(self, wallet):
        request = self.env["credit.request"].create(
            {"wallet_id": wallet.id, "amount": 1000, "no_order": True}
        )
        request.state = "pending"
        return request

    ## A portal user cannot make Odoo call Cyclos as administrator

    def test_portal_cannot_remotely_call_cyclos_methods(self):
        mallory, own_wallet = self._member("mallory", "666")
        _victim, victim_wallet = self._member("victim", "777")
        calls = [
            (self.currency, "cyclos_rest_call", "GET", "/users"),
            (own_wallet, "credit_wallet", 1000000),
            (own_wallet, "get_wallet_balance"),
            (victim_wallet, "get_wallet_balance"),
            (victim_wallet, "force_cyclos_password", "mallory-password"),
            (victim_wallet, "cyclos_create_user_token", "777", "guess"),
            (victim_wallet, "cyclos_remove_user_token", "777", "guess"),
            (self._pending_credit_request(own_wallet), "credit_wallet"),
            (self._pending_credit_request(own_wallet), "compute_amount_to_credit"),
        ]
        for records, method, *args in calls:
            with self.subTest(model=records._name, method=method):
                with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
                    self._assert_refused(
                        partial(self._remote_call, mallory, records, method, *args)
                    )
                self.assertFalse(cyclos.called)

    def test_portal_cannot_open_a_cyclos_session_of_a_new_member(self):
        """Only the link e-mailed to the holder sends to the Cyclos session
        opened with their temporary password."""
        mallory, _own_wallet = self._member("mallory", "666")
        _victim, victim_wallet = self._new_member("victim", "777")
        with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
            self._assert_refused(
                partial(
                    self._remote_call,
                    mallory,
                    victim_wallet,
                    "cyclos_password_setup_redirect",
                )
            )
        self.assertFalse(cyclos.called)

    def test_cyclos_user_creation_is_not_remote(self):
        """Only the wallet creation wizard creates Cyclos users."""
        self._assert_refused(
            lambda: get_public_method(self.env["res.partner"], "cyclos_add_user")
        )

    def test_portal_cannot_use_wallet_form_buttons(self):
        """The buttons call Cyclos before writing: rights are checked first."""
        mallory, _own_wallet = self._member("mallory", "666")
        _victim, pending_wallet = self._member("pending", "777", "pending")
        _victim, active_wallet = self._member("active", "778")
        buttons = [
            (pending_wallet, "cyclos_validate_user"),
            (pending_wallet, "cyclos_activate_user"),
            (active_wallet, "cyclos_block_user"),
            (active_wallet, "cyclos_disable_user"),
        ]
        for wallet, button in buttons:
            with self.subTest(button=button):
                with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
                    with self.assertRaises(AccessError):
                        self._remote_call(mallory, wallet, button)
                self.assertFalse(cyclos.called)

    def test_form_buttons_need_write_access(self):
        """An internal user reads every wallet and currency but cannot write
        on them: the form buttons that e-mail the holder or change Cyclos
        users refuse them before doing anything."""
        clerk = self._user("clerk", "base.group_user")
        _member, wallet = self._new_member("member", "777")
        buttons = [
            (wallet, "cyclos_send_password_setup_email"),
            (wallet, "cyclos_sync_user_fields"),
            (self.currency, "cyclos_sync_all_user_fields"),
        ]
        for records, button in buttons:
            with self.subTest(button=button):
                mails = self.env["mail.mail"].search_count([])
                with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
                    with self.assertRaises(AccessError):
                        self._remote_call(clerk, records, button)
                self.assertFalse(cyclos.called)
                self.assertEqual(self.env["mail.mail"].search_count([]), mails)

    def test_portal_cannot_read_other_wallet_sync_values(self):
        portal = self._user("caller", "base.group_portal")
        _holder, wallet = self._member("holder", "777")
        fields = [
            "cyclos_user_values",
            "cyclos_user_values_error",
            "cyclos_user_values_sent",
            "cyclos_user_values_refused",
            "cyclos_user_sync_error",
        ]
        self.assertEqual(self._remote_call(portal, wallet, "read", ["id"])[0]["id"], wallet.id)
        for field in fields:
            with self.subTest(field=field, path="rpc"), self.assertRaises(AccessError):
                self._remote_call(portal, wallet, "read", [field])
            with self.subTest(field=field, path="read"), self.assertRaises(AccessError):
                wallet.with_user(portal).read([field])
        self.assertFalse(set(fields) & wallet.with_user(portal).read()[0].keys())

    ## What still calls Cyclos

    def test_wallet_manager_uses_wallet_form_buttons(self):
        manager = self._user(
            "manager",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
        )
        _member, wallet = self._member("member", "777")
        with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
            self._remote_call(manager, wallet, "cyclos_block_user")
        self.assertEqual(
            cyclos.call_args_list[0].args,
            ("post", "http://cyclos.invalid/api/777/status"),
        )
        self.assertEqual(wallet.cyclos_status, "blocked")

    def test_wallet_manager_creates_cyclos_wallet(self):
        manager = self._user(
            "manager",
            "base.group_user",
            "lcc_lokavaluto_app_connection.group_wallet_accounts_manager",
        )
        partner = self.env["res.partner"].create(
            {"name": "New Member", "email": "new.member@example.com"}
        )
        wizard = (
            self.env["create.cyclos.wallet"]
            .with_user(manager)
            .create({"partner_id": partner.id, "alt_currency_id": self.currency.id})
        )
        with patch(REQUESTS, side_effect=cyclos_response):
            wizard.create_cyclos_wallet()
        self.assertEqual(partner.lcc_backend_ids.cyclos_id, "424242")

    def test_member_login_sets_cyclos_password_and_token(self):
        """The app login hands the member's password and a session to Cyclos."""
        member, wallet = self._member("member", "777")
        ## The public collection has no model: stand in for it.
        collection = SimpleNamespace(
            _name="lokavaluto.public.services", env=self.env(user=member)
        )
        auth = WorkContext(model_name="res.partner", collection=collection).component(
            usage="auth"
        )
        http_request = Mock(
            httprequest=Mock(authorization=Mock(password="member-pw"))
        )
        as_new_request(self.env)
        with patch(
            "odoo.addons.lcc_cyclos_base.services.auth_services.request", http_request
        ), patch(REQUESTS, side_effect=cyclos_response) as cyclos:
            data = auth._add_token_data(
                member.partner_id.get_partner_wallets_credentials(), member.partner_id
            )
        (password_call, session_call) = cyclos.call_args_list
        self.assertIn("/777/passwords/", password_call.args[1])
        self.assertEqual(
            json.loads(password_call.kwargs["data"])["newPassword"], "member-pw"
        )
        self.assertEqual(session_call.kwargs["auth"].password, "member-pw")
        self.assertEqual(data[0]["accounts"][0]["token"], "session-token")

    def test_paid_credit_request_credits_cyclos_wallet(self):
        """Once paid, the request is credited by the post-commit hook."""
        self.currency.activate_automatic_topup = True
        _member, wallet = self._member("member", "777")
        request = self._pending_credit_request(wallet)
        ## The post-commit hook body, run inside the test transaction.
        hook = type(request)._check_pending_requests_to_credit.__wrapped__
        with patch(REQUESTS, side_effect=cyclos_response) as cyclos:
            hook(request)
        self.assertEqual(
            cyclos.call_args.args, ("post", "http://cyclos.invalid/api/system/payments")
        )
        self.assertEqual(request.state, "done")
