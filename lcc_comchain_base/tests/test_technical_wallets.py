import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form, tagged

from .common import ComchainTestCase

CURRENCY_MODULE = "odoo.addons.lcc_comchain_base.models.res_alt_currency"
WALLET_MODULE = "odoo.addons.lcc_comchain_base.models.wallet"


@tagged("technical_wallets")
class TestComchainTechnicalWallets(ComchainTestCase):
    """Safe and Odoo wallets are resolved in the currency they serve.

    The same technical partners serve two currencies, and the wallets of the
    other currency sort first by name: a "first wallet of the partner" lookup
    picks the wrong one.
    """

    def setUp(self):
        super().setUp()
        self.Wallet = self.env["res.wallet"]
        self.currency = self.comchain_currency
        self.other_currency = self.env["res.alt.currency"].create(
            {
                "name": "Other Comchain",
                "ident": "othercomchain",
                "active": True,
                "engine": "comchain",
            }
        )
        self.safe_partner = self.env["res.partner"].create({"name": "Safe"})
        self.odoo_partner = self.env["res.partner"].create({"name": "Odoo"})
        self.other_safe = self._wallet(self.safe_partner, self.other_currency, "a5")
        self.other_odoo = self._wallet(
            self.odoo_partner, self.other_currency, "a0", pwd="other-pwd"
        )
        self.safe = self._wallet(self.safe_partner, self.currency, "f5")
        self.odoo = self._wallet(self.odoo_partner, self.currency, "f0", pwd="pwd")
        for currency in (self.currency, self.other_currency):
            currency.write(
                {
                    "safe_wallet_partner_id": self.safe_partner.id,
                    "odoo_wallet_partner_id": self.odoo_partner.id,
                }
            )
        self.user_partner = self.env["res.partner"].create({"name": "Alice"})
        self.user_wallet = self._wallet(self.user_partner, self.currency, "u1")

    def _wallet(self, partner, currency, addr, pwd="", **vals):
        return self.Wallet.create(
            {
                "name": f"comchain:{addr}",
                "ident": addr,
                "comchain_id": addr,
                "alt_currency_id": currency.id,
                "partner_id": partner.id,
                "comchain_status": "active",
                "comchain_wallet": json.dumps(addr),
                "comchain_wallet_pwd": pwd,
                **vals,
            }
        )

    def _force_partner(self, wallet, partner):
        """Move a wallet to ``partner`` bypassing the constraints."""
        self.env.cr.execute(
            "UPDATE res_wallet SET partner_id = %s WHERE id = %s",
            (partner.id, wallet.id),
        )
        self.env.invalidate_all()

    ## Resolver

    def test_accessors_return_the_wallets_of_each_currency(self):
        self.assertEqual(self.currency._get_safe_wallet(), self.safe)
        self.assertEqual(self.currency._get_odoo_wallet(), self.odoo)
        self.assertEqual(self.other_currency._get_safe_wallet(), self.other_safe)
        self.assertEqual(self.other_currency._get_odoo_wallet(), self.other_odoo)

    ## Constraints

    def test_second_wallet_of_a_technical_partner_is_refused(self):
        for partner in (self.safe_partner, self.odoo_partner):
            with self.subTest(partner=partner.name):
                with self.assertRaisesRegex(
                    ValidationError, "cannot have several wallets"
                ):
                    with self.env.cr.savepoint():
                        self._wallet(partner, self.currency, f"x{partner.id}")

    def test_wallets_allowed_elsewhere_and_for_ordinary_partners(self):
        third = self.env["res.alt.currency"].create(
            {"name": "Third", "ident": "third", "engine": "comchain"}
        )
        self._wallet(self.safe_partner, third, "s3")
        self._wallet(self.user_partner, self.currency, "u2")
        self.assertEqual(
            len(self.user_partner.lcc_backend_ids.filtered(
                lambda w: w.alt_currency_id == self.currency
            )),
            2,
        )

    def test_archived_second_wallet_is_allowed_until_reactivated(self):
        archived = self._wallet(
            self.safe_partner, self.currency, "old", active=False
        )
        self.assertEqual(self.currency._get_safe_wallet(), self.safe)
        with self.assertRaisesRegex(ValidationError, "cannot have several wallets"):
            with self.env.cr.savepoint():
                archived.active = True

    def test_moving_a_wallet_to_a_technical_partner_is_refused(self):
        with self.assertRaisesRegex(ValidationError, "cannot have several wallets"):
            with self.env.cr.savepoint():
                self.user_wallet.partner_id = self.safe_partner

    def test_choosing_a_partner_with_several_wallets_is_refused(self):
        self._wallet(self.user_partner, self.currency, "u2")
        for field in ("safe_wallet_partner_id", "odoo_wallet_partner_id"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(
                    ValidationError, "cannot have several wallets"
                ):
                    with self.env.cr.savepoint():
                        self.currency[field] = self.user_partner

    def test_choosing_a_partner_without_wallet_is_allowed(self):
        """The partner is usually chosen before its wallet is created."""
        newcomer = self.env["res.partner"].create({"name": "New safe"})
        self.currency.safe_wallet_partner_id = newcomer
        with self.assertRaisesRegex(UserError, "has no wallet in currency"):
            self.currency._get_safe_wallet()

    def test_existing_misconfiguration_does_not_block_other_wallets(self):
        """Only the partner of the changed wallet is checked."""
        self._force_partner(self._wallet(self.user_partner, self.currency, "s2"),
                            self.safe_partner)
        self._wallet(self.user_partner, self.currency, "u3")

    ## Automatic top-up

    def _newcomer(self):
        """A partner chosen before its wallet is created."""
        return self.env["res.partner"].create({"name": "Newcomer"})

    def _assert_automatic_topup_refused(self, reason):
        """The currency tells why, and the option cannot be turned on."""
        self.currency.invalidate_recordset(["automatic_topup_issue"])
        self.assertRegex(self.currency.automatic_topup_issue, reason)
        with self.assertRaisesRegex(ValidationError, reason):
            with self.env.cr.savepoint():
                self.currency.activate_automatic_topup = True
        self.assertFalse(self.currency.activate_automatic_topup)

    def test_automatic_topup_is_accepted_with_both_technical_wallets(self):
        """Only the Odoo wallet signs: the safe wallet needs no password."""
        self.assertFalse(self.safe.comchain_wallet_pwd)
        self.assertFalse(self.currency.automatic_topup_issue)
        self.currency.activate_automatic_topup = True
        self.assertTrue(self.currency.activate_automatic_topup)

    def test_automatic_topup_needs_both_technical_partners(self):
        for field, role in (
            ("odoo_wallet_partner_id", "Odoo wallet"),
            ("safe_wallet_partner_id", "safe wallet"),
        ):
            with self.subTest(field=field):
                partner = self.currency[field]
                self.currency[field] = False
                self._assert_automatic_topup_refused(
                    f"No {role} partner is configured for currency"
                )
                self.currency[field] = partner

    def test_automatic_topup_needs_a_wallet_of_both_technical_partners(self):
        newcomer = self._newcomer()
        for field, role in (
            ("odoo_wallet_partner_id", "Odoo wallet"),
            ("safe_wallet_partner_id", "safe wallet"),
        ):
            with self.subTest(field=field):
                partner = self.currency[field]
                self.currency[field] = newcomer
                self._assert_automatic_topup_refused(
                    f"The {role} partner Newcomer .* has no wallet in currency"
                )
                self.currency[field] = partner

    def test_automatic_topup_needs_the_key_of_the_odoo_wallet(self):
        for field, label in (
            ("comchain_wallet", "Crypted json wallet"),
            ("comchain_wallet_pwd", "Wallet Password"),
        ):
            with self.subTest(field=field):
                value = self.odoo[field]
                self.odoo[field] = False
                self._assert_automatic_topup_refused(
                    f"comchain:f0 cannot sign top-ups, it has no {label}"
                )
                self.odoo[field] = value

    def test_technical_partners_stay_valid_while_automatic_topup_is_on(self):
        newcomer = self._newcomer()
        self.currency.activate_automatic_topup = True
        with self.assertRaisesRegex(ValidationError, "has no wallet in currency"):
            with self.env.cr.savepoint():
                self.currency.odoo_wallet_partner_id = newcomer
        # Turned off, a partner can be chosen before its wallet is created.
        self.currency.write(
            {
                "activate_automatic_topup": False,
                "odoo_wallet_partner_id": newcomer.id,
            }
        )

    def test_broken_automatic_topup_is_told_and_can_only_be_turned_off(self):
        """Activated before this check, or its Odoo wallet was archived since."""
        self.currency.activate_automatic_topup = True
        self.odoo.active = False
        self.currency.invalidate_recordset(["automatic_topup_issue"])
        self.assertRegex(
            self.currency.automatic_topup_issue,
            "The automatic top-up cannot work: .* has no wallet in currency",
        )
        # The rest of the currency can still be edited.
        self.currency.message_from = "Top-up"
        with Form(self.currency) as form:
            form.activate_automatic_topup = False
            with self.assertRaises(AssertionError):
                form.activate_automatic_topup = True
        self.assertFalse(self.currency.activate_automatic_topup)

    def test_currency_form_follows_the_partners_being_edited(self):
        newcomer = self._newcomer()
        with Form(self.currency) as form:
            self.assertFalse(form.automatic_topup_issue)
            form.odoo_wallet_partner_id = newcomer
            self.assertRegex(
                form.automatic_topup_issue,
                "The Odoo wallet partner Newcomer .* has no wallet in currency",
            )
            with self.assertRaises(AssertionError):
                form.activate_automatic_topup = True
            form.odoo_wallet_partner_id = self.odoo_partner
            self.assertFalse(form.automatic_topup_issue)
            form.activate_automatic_topup = True
        self.assertTrue(self.currency.activate_automatic_topup)

    def test_new_currency_form_tells_what_automatic_topup_needs(self):
        """Its technical wallets can only be created once it is saved."""
        form = Form(self.env["res.alt.currency"])
        form.name = "New"
        form.ident = "new"
        form.engine = "comchain"
        self.assertRegex(
            form.automatic_topup_issue, "No Odoo wallet partner is configured"
        )
        form.odoo_wallet_partner_id = self.odoo_partner
        self.assertRegex(form.automatic_topup_issue, "has no wallet in currency New")
        with self.assertRaises(AssertionError):
            form.activate_automatic_topup = True

    ## Reconversion detection

    def _tx(self, addr_to, hash_, ident="testcomchain"):
        return SimpleNamespace(
            hash=hash_,
            currency=SimpleNamespace(name=ident),
            full_tx=SimpleNamespace(
                is_cc_transaction=True,
                status=0,
                addr_to=f"0x{addr_to}",
                addr_from="0xu1",
                sent=150,
                received_at=None,
            ),
        )

    def _read_block(self, currency, txs):
        pyc3l = MagicMock()
        pyc3l.BlockByNumber.return_value.bc_txs = txs
        with patch(f"{CURRENCY_MODULE}.pyc3l", pyc3l), patch(
            "odoo.sql_db.Cursor.commit"
        ) as commit:
            result = list(currency._retrieve_last_debit_transactions(1, 1))
        return result, pyc3l, commit

    def test_reconversion_is_detected_on_the_safe_wallet_of_the_currency(self):
        txs = [self._tx("a5", "0xother"), self._tx("f5", "0xown")]
        result, _pyc3l, _commit = self._read_block(self.currency, txs)
        self.assertEqual([tx["transaction_id"] for tx in result], ["0xown"])
        self.assertEqual(result[0]["sender"], "comchain:u1")
        self.assertEqual(result[0]["amount"], 1.5)

    def test_missing_safe_wallet_stops_before_reading_any_block(self):
        self.currency.safe_wallet_partner_id = False
        pyc3l = MagicMock()
        with patch(f"{CURRENCY_MODULE}.pyc3l", pyc3l), patch(
            "odoo.sql_db.Cursor.commit"
        ) as commit:
            with self.assertRaisesRegex(UserError, "No safe wallet partner"):
                list(self.currency._retrieve_last_debit_transactions(1, 1))
        pyc3l.BlockByNumber.assert_not_called()
        commit.assert_not_called()
        self.assertEqual(self.currency.last_block_checked_nb, 0)

    ## Top-up

    def _top_up(self, wallet=None):
        comchain_wallet = MagicMock()
        comchain_wallet.transferOnBehalfOf.return_value = "tx-hash"
        pyc3l = MagicMock()
        pyc3l.Wallet.from_json.return_value = comchain_wallet
        with patch(f"{WALLET_MODULE}.pyc3l", pyc3l), patch(
            f"{WALLET_MODULE}.check_transaction_content", return_value=False
        ):
            result = (wallet or self.user_wallet)._credit_wallet(10)
        return result, pyc3l, comchain_wallet

    def test_top_up_uses_the_technical_wallets_of_the_currency(self):
        result, pyc3l, comchain_wallet = self._top_up()
        self.assertEqual(
            result, {"success": True, "response": "tx-hash", "error": ""}
        )
        pyc3l.Wallet.from_json.assert_called_once_with(self.odoo.comchain_wallet)
        comchain_wallet.unlock.assert_called_once_with("pwd")
        comchain_wallet.transferOnBehalfOf.assert_called_once_with(
            "0xf5",
            "0xu1",
            10,
            message_from=self.currency.message_from,
            message_to=self.currency.message_to,
        )

    def test_top_up_reports_a_misconfiguration_without_sending(self):
        no_partner = self.env["res.partner"]
        newcomer = self.env["res.partner"].create({"name": "New Odoo"})
        cases = (
            ("odoo_wallet_partner_id", no_partner, "No Odoo wallet partner"),
            ("odoo_wallet_partner_id", newcomer, "has no wallet in currency"),
            ("safe_wallet_partner_id", no_partner, "No safe wallet partner"),
        )
        for field, partner, message in cases:
            with self.subTest(field=field, partner=partner.name):
                self.currency[field] = partner
                result, pyc3l, _wallet = self._top_up()
                self.assertFalse(result["success"])
                self.assertIn(message, result["error"])
                pyc3l.Wallet.from_json.assert_not_called()
                self.currency.write(
                    {
                        "safe_wallet_partner_id": self.safe_partner.id,
                        "odoo_wallet_partner_id": self.odoo_partner.id,
                    }
                )

    def test_top_up_refuses_an_ambiguous_odoo_wallet(self):
        self._force_partner(
            self._wallet(self.user_partner, self.currency, "f9"), self.odoo_partner
        )
        result, pyc3l, _wallet = self._top_up()
        self.assertFalse(result["success"])
        self.assertIn("comchain:f0, comchain:f9", result["error"])
        pyc3l.Wallet.from_json.assert_not_called()

    def test_failed_top_up_puts_the_credit_request_in_error(self):
        self.currency.odoo_wallet_partner_id = False
        request = self.env["credit.request"].create(
            {
                "wallet_id": self.user_wallet.id,
                "amount": 10,
                "state": "error",
                "no_order": True,
            }
        )
        with patch.object(
            type(request),
            "_compute_amount_to_credit",
            return_value={"amount": 10},
        ), patch(f"{WALLET_MODULE}.pyc3l") as pyc3l:
            request._credit_wallet()
        self.assertEqual(request.state, "error")
        self.assertIn("No Odoo wallet partner", request.error_message)
        pyc3l.Wallet.from_json.assert_not_called()

    ## Gas refill

    def test_gas_refill_skips_a_misconfigured_currency(self):
        """A bad currency is logged; the next one is still refilled."""
        broken = self.env["res.alt.currency"].create(
            {"name": "Broken", "ident": "broken", "engine": "comchain"}
        )
        # Process the broken currency first.
        currencies = broken | self.currency
        sent = []

        def send(wallet, dest, amount, message_from="", message_to=""):
            sent.append((wallet, dest, amount))

        with patch.object(
            type(self.Wallet), "_send_nant_transaction", autospec=True,
            side_effect=send,
        ), patch.object(
            type(self.env["res.alt.currency"]), "search", autospec=True,
            return_value=currencies,
        ), self.assertLogs(CURRENCY_MODULE, level="ERROR") as logs:
            self.env["res.alt.currency"]._cron_auto_gas_filling()
        self.assertEqual(sent, [(self.odoo, self.odoo, 0.00)])
        self.assertIn("No Odoo wallet partner is configured for currency Broken",
                      logs.output[0])

    ## Credentials sent to the app

    def _credentials_safe_recipient(self):
        user = self._make_users("bob")
        safe_user = self._make_users("safe")
        self._force_partner(self.safe, safe_user.partner_id)
        self._force_partner(self.other_safe, safe_user.partner_id)
        for currency in (self.currency, self.other_currency):
            currency.safe_wallet_partner_id = safe_user.partner_id
        wallet = self._make_comchain_wallet(user, addr="b1")
        self.env["reconversion.rule"].create(
            {
                "name": "Reconversion of b1",
                "wallet_domain": f"[('id', '=', {wallet.id})]",
                "is_reconversion_allowed": True,
            }
        )
        return wallet, safe_user.partner_id

    def test_credentials_list_only_the_safe_wallet_of_the_currency(self):
        wallet, _safe_partner = self._credentials_safe_recipient()
        data = wallet.get_wallet_json_data()
        self.assertEqual(
            data["safe_wallet_recipient"]["monujo_backends"],
            {"comchain:testcomchain": ["f5"]},
        )

    def test_credentials_without_safe_wallet_when_it_is_ambiguous(self):
        wallet, safe_partner = self._credentials_safe_recipient()
        self._force_partner(self._wallet(self.user_partner, self.currency, "f6"),
                            safe_partner)
        with self.assertLogs(WALLET_MODULE, level="ERROR") as logs:
            data = wallet.get_wallet_json_data()
        self.assertNotIn("safe_wallet_recipient", data)
        self.assertIn("has several wallets in currency", logs.output[0])
        # The rest of the credentials is still returned.
        self.assertEqual(data["type"], "comchain:testcomchain")
