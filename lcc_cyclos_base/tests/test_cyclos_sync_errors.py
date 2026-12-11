from unittest.mock import patch

import requests
from odoo.tests import tagged

from .common import FakeCyclosUsers, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase


@tagged("post_install", "-at_install")
class TestCyclosSyncErrors(CyclosUserFieldsCase):
    def _running(self):
        currency = self._currency({"name": '"Updated"'})
        admin = self.env.ref("base.user_admin")
        plan = self._definition(currency.with_user(admin), automatic=True).sudo()
        wallet = self._wallet(currency, cyclos_id="77")
        fake = FakeCyclosUsers(edit_data={"77": {"name": "Old", "version": 2}})
        return plan, wallet, fake

    def test_lost_response_rechecks_without_duplicate_write_or_todo(self):
        plan, wallet, fake = self._running()

        def lose_response(method, url, **kwargs):
            response = fake(method, url, **kwargs)
            if method == "put":
                raise requests.Timeout("write result unknown")
            return response

        with patch(REQUEST_PATH, side_effect=lose_response):
            wallet._cron_cyclos_sync_user_fields()
        entry = plan.entry_ids.ensure_one()
        self.assertEqual(entry.state, "uncertain")
        self.assertFalse(wallet.activity_ids)
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertNotEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)
        fake.calls.clear()
        with patch(REQUEST_PATH, side_effect=fake):
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual([(m, url.split("/api")[1]) for m, url, _ in fake.calls], [
            ("get", "/77/group"), ("get", "/users/77/data-for-edit"),
        ])
        self.assertEqual(entry.state, "uncertain")
        self.assertEqual(wallet.cyclos_user_values_sent, entry.values_snapshot)
        self.assertFalse(wallet.cyclos_user_sync_needed or wallet.cyclos_user_sync_error)
        self.assertFalse(wallet.activity_ids)

    def test_missing_user_group_read_is_reported_once_and_not_retried(self):
        plan, wallet, fake = self._running()
        response = requests.Response()
        response.status_code = 404
        response.url = "https://cyclos.example.test/api/77/group"
        with patch(REQUEST_PATH, side_effect=requests.HTTPError("not found", response=response)) as http:
            wallet._cron_cyclos_sync_user_fields()
            self.assertEqual(plan.entry_ids.state, "missing")
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(http.call_count, 1)

    def test_group_read_refusal_blocks_same_values(self):
        plan, wallet, _fake = self._running()
        response = requests.Response()
        response.status_code = 403
        response.url = "https://cyclos.example.test/api/77/group"
        with patch(REQUEST_PATH, side_effect=requests.HTTPError("forbidden", response=response)) as http:
            wallet._cron_cyclos_sync_user_fields()
            self.assertEqual(plan.entry_ids.state, "refused")
            self.assertEqual(wallet.cyclos_user_values_refused, wallet.cyclos_user_values)
            wallet._cron_cyclos_sync_user_fields()
        self.assertEqual(http.call_count, 1)

    def test_selection_distinguishes_build_and_write_failures(self):
        for error, expected in ((ValueError("rejected"), "refused"),
                                (requests.ConnectionError("offline"), "failed"),
                                (requests.Timeout("no read response"), "failed"),
                                (RuntimeError("unexpected"), "failed")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.env["cyclos.user.sync.preview.wallet"]._error_state(error), expected)
