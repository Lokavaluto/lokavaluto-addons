from unittest.mock import MagicMock, patch

from marshmallow import EXCLUDE

from odoo.exceptions import MissingError

from odoo.addons.component.tests.common import TransactionComponentCase

from .. import services as svc
from ..datamodel.payment_request_info import ListPaymentRequestsParams
from .common import as_new_request


class TestLccApiBackendRequired(TransactionComponentCase):
    """Only a financial backend add-on authenticates the caller's wallet.

    Without one, the endpoints acting on that wallet refuse: the header
    alone, which anyone can write, gives access to nothing.
    """

    def test_payment_requests_are_not_listed_without_backend(self):
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        currency = self.env["res.alt.currency"].create(
            {
                "name": "No backend currency",
                "ident": "no-backend",
                "engine": "foo",
                "currency_unit_product_id": product.id,
            }
        )
        owner = self.env["res.partner"].create({"name": "Wallet owner"})
        wallet = self.env["res.partner.backend"].create(
            {
                "name": "foo:owner",
                "ident": "owner",
                "alt_currency_id": currency.id,
                "partner_id": owner.id,
            }
        )
        self.env["payment.request"].create(
            {
                "creator_wallet_id": wallet.id,
                "sender_wallet_id": wallet.id,
                "receiver_wallet_id": wallet.id,
                "alt_currency_id": currency.id,
                "amount": 10,
            }
        )
        stranger = self.env["res.users"].create(
            {"name": "Stranger", "login": "no_backend_stranger"}
        )
        request = MagicMock(_common_features=None)
        request.httprequest.headers = {
            "X-Lokapi-Caller-User-Uri": f"{currency.uri}/user/{wallet.ident}"
        }
        request.future_response.headers = {}
        as_new_request(self.env)
        collection = (
            self.env["lokavaluto.private.services"].with_user(stranger).browse(1)
        )
        with collection.work_on("res.partner.backend") as work:
            service = work.component(usage="payment_request")
            ## As base_rest loads request parameters: unknown ones are dropped.
            params = ListPaymentRequestsParams.load(
                {"wallet_uri": wallet.uri, "currency_uri": currency.uri},
                unknown=EXCLUDE,
            )
            with patch.object(svc, "request", request):
                with self.assertRaisesRegex(MissingError, "No backend configured"):
                    service.list_payment_requests(params)
