from odoo.tests import HttpCase, tagged

from odoo.addons.web.tests.test_js import qunit_error_checker


@tagged("post_install", "-at_install")
class TestCyclosSyncAutoRefreshJs(HttpCase):
    """Run the browser tests of the preview form's automatic refresh."""

    def test_preview_form_refresh_in_browser(self):
        self.browser_js("/web/tests?mod=web&filter=lcc_cyclos_base", "", "", login="admin",
                        timeout=600, error_checker=qunit_error_checker)
