from odoo import Command, api, http
from odoo.exceptions import AccessError
from odoo.service.model import get_public_method
from odoo.tests import HttpCase, tagged

PASSWORD = "Membership-Test-1!"

## What ``/web/dataset/call_kw`` answers for a private method (AccessError)
## or for a name that is not a method (AttributeError).
REFUSED = (AccessError, AttributeError)


@tagged("post_install", "-at_install")
class TestMembershipLine(HttpCase):
    """The membership line of an order is added by the registration flows
    only, on the order they chose and at a price they checked."""

    def setUp(self):
        super().setUp()
        Template = self.env["product.template"]
        self.membership = Template.create(
            {
                "name": "Private membership",
                "list_price": 20,
                "detailed_type": "service",
                "is_published": True,
                "portal_private_registration_product": True,
                "dynamic_price": True,
            }
        )
        self.other_product = Template.create(
            {
                "name": "Not a membership",
                "list_price": 5,
                "detailed_type": "service",
                "is_published": True,
            }
        )
        self.team = self.env["crm.team"].create({"name": "Membership test team"})
        self.member = self.env["res.users"].create(
            {
                "name": "Member",
                "login": "membership_test_member",
                "password": PASSWORD,
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            }
        )
        ## The registration puts the cart in the member's company.
        self.member.partner_id.company_id = self.env.company

    ## Helpers

    def _subscribe(self, **form):
        """Post the private registration form as the member."""
        self.authenticate(self.member.login, PASSWORD)
        data = {
            "csrf_token": http.Request.csrf_token(self),
            "firstname": "Marie",
            "lastname": "Subscriber",
            "team_id": str(self.team.id),
            **form,
        }
        return self.url_open(
            "/membership/subscribe_member", data=data, allow_redirects=False
        )

    def _member_lines(self, template):
        self.env.invalidate_all()
        return self.env["sale.order.line"].search(
            [
                ("order_partner_id", "=", self.member.partner_id.id),
                ("product_id.product_tmpl_id", "=", template.id),
            ]
        )

    def _order(self):
        return self.env["sale.order"].create({"partner_id": self.member.partner_id.id})

    ## What a portal user must not do

    def test_membership_line_creation_is_not_remote(self):
        """It writes as superuser at the given price: no remote caller."""
        order = self._order()
        Order = self.env["sale.order"].with_user(self.member)
        vals = {
            "member_product_id": self.membership.id,
            "order_id": order.id,
            "total_membership": -99,
        }
        for method in ("create_membership", "_create_membership"):
            with self.subTest(method=method):
                try:
                    get_public_method(Order, method)
                    api.call_kw(Order, method, [vals], {})
                except REFUSED:
                    continue
                self.fail("The remote call was accepted")
        self.assertFalse(order.order_line)

    def test_subscription_refuses_other_products(self):
        response = self._subscribe(product_id=str(self.other_product.id))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self._member_lines(self.other_product))
        self.assertEqual(self.member.partner_id.name, "Member")

    def test_subscription_refuses_amount_below_tariff(self):
        for amount in ("-99", "19.99", "not a number"):
            with self.subTest(amount=amount):
                response = self._subscribe(
                    product_id=str(self.membership.id), total_membership=amount
                )
                self.assertEqual(response.status_code, 400)
        self.assertFalse(self._member_lines(self.membership))
        self.assertEqual(self.member.partner_id.name, "Member")

    ## What the registration flows still do

    def test_subscription_adds_membership_to_cart(self):
        response = self._subscribe(
            product_id=str(self.membership.id), total_membership="25"
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["Location"].endswith("/shop/cart"))
        (line,) = self._member_lines(self.membership)
        self.assertEqual((line.price_unit, line.product_uom_qty), (25, 1))

    def test_subscription_without_amount_uses_the_tariff(self):
        response = self._subscribe(product_id=str(self.membership.id))
        self.assertEqual(response.status_code, 303)
        (line,) = self._member_lines(self.membership)
        self.assertEqual(line.price_unit, 20)

    def test_validated_lead_puts_its_membership_on_the_order(self):
        """What ``_create_organization_so_and_invoice`` does first."""
        lead = self.env["crm.lead"].create(
            {
                "name": "Organization application",
                "membership_product_id": self.membership.id,
                "total_membership": 30,
            }
        )
        order, other_order = self._order(), self._order()
        vals = lead._get_membership_values(order)
        order.sudo()._create_membership(vals)
        (line,) = order.order_line
        self.assertEqual(line.product_id.product_tmpl_id, self.membership)
        self.assertEqual(line.price_unit, 30)
        ## The line goes on the order the method is called on, no other.
        with self.assertRaises(ValueError):
            other_order.sudo()._create_membership(dict(vals, order_id=order.id))
        self.assertFalse(other_order.order_line)
