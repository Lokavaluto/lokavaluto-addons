from odoo import Command, http
from odoo.tests import HttpCase, tagged

PASSWORD = "Request-Routes-Test-1!"

## Routes receiving the request forms of the members portal and of the
## website.  Each form posts to it with a CSRF token.
PORTAL_ROUTES = (
    "/affiliation/send_request",
    "/membership/send_request",
    "/membership/organization_renewal_request",
)
WEBSITE_ROUTE = "/web/send_request"


@tagged("post_install", "-at_install")
class TestRequestRoutes(HttpCase):
    """The request routes only answer the forms that post to them: a
    plain GET (what crawlers send) is refused without creating anything
    and without raising an error."""

    def setUp(self):
        super().setUp()
        self.member = self.env["res.users"].create(
            {
                "name": "Requester",
                "login": "request_routes_test_member",
                "password": PASSWORD,
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            }
        )

    def _lead_count(self):
        return self.env["crm.lead"].sudo().with_context(active_test=False).search_count([])

    def _post(self, route, **form):
        data = {"csrf_token": http.Request.csrf_token(self), **form}
        return self.url_open(route, data=data)

    def test_get_is_refused(self):
        before = self._lead_count()
        self.authenticate(None, None)
        for route in PORTAL_ROUTES + (WEBSITE_ROUTE,):
            with self.subTest(route=route):
                response = self.url_open(route)
                self.assertEqual(response.status_code, 405)
        self.assertEqual(self._lead_count(), before)

    def test_portal_forms_still_create_a_request(self):
        self.authenticate(self.member.login, PASSWORD)
        for route in PORTAL_ROUTES:
            with self.subTest(route=route):
                name = "Structure via %s" % route
                response = self._post(route, company_name=name)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    self.env["crm.lead"].sudo().search([("name", "=", name)])
                )

    def test_website_form_still_creates_a_request(self):
        self.authenticate(None, None)
        name = "Structure via the website"
        response = self._post(WEBSITE_ROUTE, company_name=name)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.env["crm.lead"].sudo().search([("name", "=", name)]))

    def test_post_without_csrf_token_is_refused(self):
        before = self._lead_count()
        self.authenticate(self.member.login, PASSWORD)
        response = self.url_open(
            "/membership/send_request", data={"company_name": "No token"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._lead_count(), before)
