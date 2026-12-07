# Copyright 2020 Lokavaluto ()
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
import math

from odoo import _, http
from odoo.exceptions import UserError
from odoo.http import request
from odoo.addons.portal.controllers.portal import CustomerPortal


class PortalPrivateRegistration(CustomerPortal):
    _PRIVATE_REGISTRATION_FIELDS = [
        "firstname",
        "lastname",
        "street",
        "street2",
        "city",
        "zipcode",
        "country_id",
        "team_id",
        "phone",
        "mobile",
        "title",
    ]

    # Variable to update to add other fields in child classes
    _EXTRA_FIELDS = []

    def _membership_get_page_view_values(self, partner, access_token, **kwargs):
        values = {
            "page_name": "portal_private_registration",
            "partner": partner,
        }
        return self._get_page_view_values(
            partner,
            access_token,
            values,
            "my_private_registration_history",
            False,
            **kwargs,
        )

    def get_private_membership_products(self):
        product_obj = request.env["product.template"]
        products = product_obj.sudo().get_private_membership_products(
            request.website.company_id.id
        )
        return products

    def _get_selected_team_id(self, partner):
        if len(request.env["res.company"].sudo().search([])) > 1:
            return (
                request.env["crm.team"]
                .sudo()
                .search(
                    [
                        ("local_group", "=", True),
                        ("company_id", "=", partner.company_id.id),
                    ]
                )
            )
        else:
            return request.env["crm.team"].sudo().search([("local_group", "=", True)])

    @http.route(
        ["/my/private_registration"],
        type="http",
        auth="user",
        website=True,
    )
    def portal_private_registration(self, access_token=None, redirect=None, **kw):
        partner = request.env.user.partner_id
        values = self._membership_get_page_view_values(partner, access_token, **kw)
        # Retrieve all the products that are proposed for private registration
        products = self.get_private_membership_products()
        # If one product only, dynamic price is allowed
        dynamic_price = False
        total_membership = 0
        if len(products) == 1:
            dynamic_price = products[0].dynamic_price
            total_membership = products[0].list_price
        titles = request.env["res.partner.title"].sudo().search([])
        countries = request.env["res.country"].sudo().search([])
        teams = self._get_selected_team_id(partner)
        error = dict()
        error_message = []

        values.update(
            {
                "products": products,
                "total_membership": total_membership,
                "dynamic_price": dynamic_price,
                "titles": titles,
                "countries": countries,
                "teams": teams,
                "error": error,
                "error_message": error_message,
            }
        )
        return request.render("lcc_members_portal.portal_private_registration", values)

    def _compute_private_form_data(self, data):
        values = {}
        for field in self._PRIVATE_REGISTRATION_FIELDS:
            if data.get(field):
                values[field] = data.pop(field)
        for field in self._EXTRA_FIELDS:
            if data.get(field):
                values[field] = data.pop(field)
        values.update(
            {
                "lastname": values["lastname"].upper(),
                "firstname": values["firstname"].title(),
                "zip": values.pop("zipcode", ""),
                "refuse_numeric_wallet_creation": data.get(
                    "refuse_numeric_wallet_creation", "off"
                )
                == "on",
                "want_newsletter_subscription": data.get(
                    "want_newsletter_subscription", "off"
                )
                == "on",
                "accept_policy": data.get("accept_policy", "off") == "on",
            }
        )
        values["name"] = values["firstname"] + " " + values["lastname"]
        # HTTP form data comes in as strings, but Odoo ORM requires integers for
        # Many2one fields. Without this conversion, the value is stored as False,
        # which breaks base_location's _check_zip constraint.
        for field in ("country_id", "team_id", "title"):
            if values.get(field):
                values[field] = int(values[field])
        return values

    def _get_subscribed_product(self, product_id):
        """Return the private membership product chosen in the form."""
        try:
            product_id = int(product_id)
        except (TypeError, ValueError):
            raise UserError(_("Please choose a membership product."))
        product = self.get_private_membership_products().filtered(
            lambda p: p.id == product_id
        )
        if not product:
            raise UserError(
                _("This product is not available for private membership.")
            )
        return product

    def _get_membership_amount(self, product, amount):
        """Return the membership price: the product's one or, when the
        product has a free amount, the amount of the form if not lower."""
        if not product.dynamic_price or not amount:
            return product.list_price
        try:
            amount = float(amount)
        except ValueError:
            amount = math.nan
        if not math.isfinite(amount):
            raise UserError(_("The membership amount is not a number."))
        if not amount:
            return product.list_price
        if amount < product.list_price:
            raise UserError(
                _("The membership amount cannot be lower than %.2f.")
                % product.list_price
            )
        return amount

    @http.route(
        ["/membership/subscribe_member"],
        type="http",
        auth="public",
        website=True,
    )
    def membership_subscription(self, **kwargs):
        ## The product and the amount come from the form: check them before
        ## writing anything.
        product = self._get_subscribed_product(kwargs.get("product_id"))
        total_membership = self._get_membership_amount(
            product, kwargs.get("total_membership")
        )

        # Update the partner data
        main_partner = request.env.user.partner_id
        values = self._compute_private_form_data(kwargs)
        main_partner.sudo().write(values)

        # Create sale order to finalize the registration process
        sale_order = request.website.sale_get_order(force_create=True)
        sale_order.company_id = main_partner.company_id.id
        sale_order.team_id = request.env["crm.team"].browse(int(values["team_id"]))
        sale_order.sudo()._create_membership(
            {"member_product_id": product.id, "total_membership": total_membership}
        )
        return request.redirect("/shop/cart")
