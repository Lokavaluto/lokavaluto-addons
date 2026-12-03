from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from ..models.credit_request import CREDIT_RESULT_CONTEXT


class TestCreditRequestPaymentLock(TransactionCase):
    """Test that recorded payments lock credit request mutations."""

    def setUp(self):
        super().setUp()

        currency_product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        ).sudo()
        self.currency = self.env["res.alt.currency"].create(
            {
                "name": "Test Currency",
                "ident": "testcurrency",
                "active": True,
                "engine": "foo",
                "currency_unit_product_id": currency_product.id,
            }
        )

        self.user = self.env["res.users"].create(
            {"name": "John Doe", "login": "payment_lock_user"}
        )
        self.partner = self.user.partner_id
        self.wallet = self.env["res.partner.backend"].create(
            {
                "partner_id": self.partner.id,
                "name": "foo:payment_lock",
                "ident": "payment_lock",
                "alt_currency_id": self.currency.id,
            }
        )
        self.other_wallet = self.env["res.partner.backend"].create(
            {
                "partner_id": self.partner.id,
                "name": "foo:payment_lock_other",
                "ident": "payment_lock_other",
                "alt_currency_id": self.currency.id,
            }
        )

        self.provider = self.env["payment.provider"].create(
            {
                "name": "Payment Lock Test Provider",
                "code": "none",
                "state": "test",
            }
        )

    def _create_credit_request(self, no_order=False):
        """Create a credit request with its own sale order by default."""
        values = {"wallet_id": self.wallet.id, "amount": 20.0}
        if no_order:
            values["no_order"] = True
        return self.env["credit.request"].create(values)

    def _create_transaction(self, state, sale_order=None, invoice=None):
        """Create a payment transaction linked to the given document.

        ``authorized`` is set through SQL because Odoo only allows it for
        providers declaring manual capture support, which this test provider
        does not. The guard under test only reads the resulting state.
        """
        create_state = "done" if state == "authorized" else state
        values = {
            "provider_id": self.provider.id,
            "reference": (
                f"PAYMENT-LOCK-{state}-"
                f"{self.env['payment.transaction'].search_count([])}"
            ),
            "amount": 20.0,
            "currency_id": self.env.company.currency_id.id,
            "partner_id": self.partner.id,
            "state": create_state,
        }
        if sale_order:
            values["sale_order_ids"] = [(6, 0, sale_order.ids)]
        if invoice:
            values["invoice_ids"] = [(6, 0, invoice.ids)]
        transaction = self.env["payment.transaction"].create(values)
        if state == "authorized":
            self.env.cr.execute(
                "UPDATE payment_transaction SET state = 'authorized' WHERE id = %s",
                (transaction.id,),
            )
            transaction.invalidate_recordset(["state"])
        return transaction

    def test_unlink_allowed_without_payment(self):
        """A credit request without payment can still be cancelled."""
        request = self._create_credit_request()
        order = request.order_id

        request.unlink()

        self.assertFalse(request.exists())
        self.assertFalse(order.exists())

    def test_unlink_refused_with_authorized_payment(self):
        """An authorized payment locks the credit request deletion."""
        request = self._create_credit_request()
        order = request.order_id
        self._create_transaction("authorized", sale_order=order)

        with self.assertRaises(UserError):
            request.unlink()

        self.assertTrue(request.exists())
        self.assertTrue(order.exists())

    def test_unlink_refused_with_done_payment(self):
        """A done payment locks the credit request deletion."""
        request = self._create_credit_request()
        order = request.order_id
        self._create_transaction("done", sale_order=order)

        with self.assertRaises(UserError):
            request.unlink()

        self.assertTrue(request.exists())
        self.assertTrue(order.exists())

    def test_unlink_refused_for_restricted_user(self):
        """The guard works for the API user, who cannot read sale orders."""
        request = self._create_credit_request()
        order = request.order_id
        self._create_transaction("done", sale_order=order)

        with self.assertRaises(UserError):
            request.with_user(self.user).sudo().unlink()

        self.assertTrue(request.exists())
        self.assertTrue(order.exists())

    def test_unlink_refused_with_invoice_payment(self):
        """A payment linked to the invoice locks the credit request deletion."""
        request = self._create_credit_request(no_order=True)
        invoice = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": self.partner.id,
                "invoice_line_ids": [
                    (
                        0,
                        0,
                        {
                            "name": "Test line",
                            "quantity": 1,
                            "price_unit": 20.0,
                        },
                    )
                ],
            }
        )
        request.write({"invoice_id": invoice.id})
        self._create_transaction("done", invoice=invoice)

        with self.assertRaises(UserError):
            request.unlink()

        self.assertTrue(request.exists())
        self.assertTrue(invoice.exists())

    def test_unlink_allowed_with_canceled_payment(self):
        """A canceled payment does not lock the credit request deletion."""
        request = self._create_credit_request()
        self._create_transaction("cancel", sale_order=request.order_id)

        request.unlink()

        self.assertFalse(request.exists())

    def test_unlink_allowed_with_pending_payment(self):
        """A pending payment is not considered recorded yet."""
        request = self._create_credit_request()
        self._create_transaction("pending", sale_order=request.order_id)

        request.unlink()

        self.assertFalse(request.exists())

    def test_write_locked_fields_refused_with_payment(self):
        """Core business fields cannot be changed once a payment is recorded."""
        request = self._create_credit_request()
        self._create_transaction("done", sale_order=request.order_id)

        values = {
            "amount": 30.0,
            "wallet_id": self.other_wallet.id,
            "requester_id": self.partner.id,
            "limit_credit_aggregation": True,
            "max_credit_amount": 100.0,
        }
        for field_name, value in values.items():
            with self.subTest(field_name=field_name):
                with self.assertRaises(UserError):
                    request.write({field_name: value})

    def test_write_state_allowed_with_payment(self):
        """Lifecycle state transitions remain allowed after payment."""
        request = self._create_credit_request()
        self._create_transaction("done", sale_order=request.order_id)

        request.write({"state": "pending"})
        request.write({"transaction_data": "credited"})
        request.write({"error_message": "temporary error"})

        self.assertEqual(request.state, "pending")

    def test_write_non_locked_field_allowed_with_payment(self):
        """Fields not listed as locked remain writable by default."""
        request = self._create_credit_request()
        self._create_transaction("done", sale_order=request.order_id)

        request.write({"transaction_data": "custom module data"})

        self.assertEqual(request.transaction_data, "custom module data")

    def test_internal_amount_update_allowed_with_payment(self):
        """The internal credit result can still update the credited amount."""
        request = self._create_credit_request()
        self._create_transaction("done", sale_order=request.order_id)

        request.with_context(**{CREDIT_RESULT_CONTEXT: True}).write({"amount": 15.0})

        self.assertEqual(request.amount, 15.0)

    def test_plain_amount_and_state_write_refused_with_payment(self):
        """The internal context cannot be bypassed by sending state with amount."""
        request = self._create_credit_request()
        self._create_transaction("done", sale_order=request.order_id)

        with self.assertRaises(UserError):
            request.write({"amount": 15.0, "state": "done"})

    def test_has_recorded_payment_compute(self):
        """The computed flag reflects the payment transaction state."""
        request = self._create_credit_request()
        self.assertFalse(request.has_recorded_payment)

        self._create_transaction("done", sale_order=request.order_id)

        self.assertTrue(request.has_recorded_payment)
