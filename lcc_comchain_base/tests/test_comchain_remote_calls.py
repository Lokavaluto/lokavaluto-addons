from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.service.model import get_public_method

from ..models.credit_request import RPLCMNT_TX_UNDERPRICED
from .common import ComchainTestCase


## What ``/web/dataset/call_kw`` answers for a private method (AccessError)
## or for a name that is not a method (AttributeError).
REFUSED = (AccessError, AttributeError)

class TestComchainRemoteCalls(ComchainTestCase):
    """The methods that move currency with the technical wallets cannot be
    called remotely (``/web/dataset/call_kw``); crons still use them."""

    def test_currency_moves_are_not_remote(self):
        methods = [
            ("res.partner.backend", "credit_wallet"),
            ("res.partner.backend", "send_nant_transaction"),
            ("res.partner.backend", "get_wallet_balance"),
            ("credit.request", "credit_wallet"),
            ("credit.request", "compute_amount_to_credit"),
            ("credit.request", "renew_credit_attempt"),
        ]
        for model, method in methods:
            with self.subTest(model=model, method=method):
                try:
                    get_public_method(self.env[model], method)
                except REFUSED:
                    continue
                self.fail("The remote call was accepted")

    def test_cron_renews_credit_request_in_error(self):
        """A credit lost by a known blockchain error is sent again."""
        safe, odoo, member = self._make_users("safe", "odoo", "member")
        self.comchain_currency.write(
            {
                "safe_wallet_partner_id": safe.partner_id.id,
                "odoo_wallet_partner_id": odoo.partner_id.id,
            }
        )
        self._make_comchain_wallet(safe, addr="5afe", comchain_id="5afe")
        self._make_comchain_wallet(
            odoo,
            addr="0d00",
            comchain_wallet='"odoo keystore"',
            comchain_wallet_pwd="odoo-password",
        )
        wallet = self._make_comchain_wallet(member, addr="a11ce", comchain_id="a11ce")
        request = self.env["credit.request"].create(
            {"wallet_id": wallet.id, "amount": 100, "no_order": True}
        )
        request.write(
            {
                "state": "error",
                "transaction_data": "lost-tx",
                "error_message": RPLCMNT_TX_UNDERPRICED,
            }
        )
        models = "odoo.addons.lcc_comchain_base.models"
        with patch(
            f"{models}.credit_request.check_transaction_content",
            return_value="still in error",
        ), patch(
            f"{models}.wallet.check_transaction_content", return_value=False
        ), patch(f"{models}.wallet.pyc3l") as pyc3l:
            transfer = pyc3l.Wallet.from_json.return_value.transferOnBehalfOf
            transfer.return_value = "new-tx"
            self.comchain_currency._check_credit_requests_in_error()
        self.assertEqual(transfer.call_args.args, ("0x5afe", "0xa11ce", 100))
        self.assertEqual(request.state, "done")
