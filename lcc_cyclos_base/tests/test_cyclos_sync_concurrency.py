import json
from unittest.mock import patch

import requests
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import FakeCyclosUsers, REQUEST_PATH
from .test_cyclos_user_fields import CyclosUserFieldsCase


@tagged("post_install", "-at_install")
class TestCyclosSyncConcurrency(CyclosUserFieldsCase):
    def _running(self, *names, **definition):
        currency = self._currency({"name": "partner_id.name"}, ident=definition.pop("ident", "concurrent"))
        plan = self._definition(currency, automatic=True, **definition)
        wallets = [self._wallet(currency, cyclos_id=remote_id, name=name) for remote_id, name in names]
        self.cr.flush()
        return plan, wallets

    def _fake(self, wallets):
        return FakeCyclosUsers(edit_data={wallet.cyclos_id: self._body("Remote") for wallet in wallets})

    def _http(self, fake, after_put=None):
        def request(method, url, **kwargs):
            if method != "put":
                return fake(method, url, **kwargs)
            remote_id = url.rsplit("/", 1)[-1]
            body = json.loads(kwargs["data"])
            self.assertEqual(body["version"], fake.edit_data[remote_id]["version"])
            result = fake(method, url, **kwargs)
            fake.edit_data[remote_id]["version"] += 1
            if after_put:
                after_put(remote_id)
            return result
        return request

    @staticmethod
    def _body(name, version=1, **custom):
        return {"name": name, "version": version, "customValues": custom}

    @staticmethod
    def _reads(remote_id):
        return [("get", f"/{remote_id}/group", None), ("get", f"/users/{remote_id}/data-for-edit", None)]

    def _transfer(self, remote_id, name, version=1, **custom):
        return self._reads(remote_id) + [
            ("put", f"/users/{remote_id}", self._body(name, version, **custom)),
            ("get", f"/users/{remote_id}/data-for-edit", None),
        ]

    def _assert_calls(self, fake, expected):
        self.assertEqual([
            (method, url.split("/api", 1)[1], json.loads(kw["data"]) if method == "put" else None)
            for method, url, kw in fake.calls
        ], expected)

    def _pass(self):
        self.cr.flush()
        self.env["cyclos.user.sync"]._process_queue(50)

    def _entry(self, wallet, **values):
        return self.env["cyclos.user.sync.entry"].search([
            ("wallet_id", "=", wallet.id), *((name, "=", value) for name, value in values.items()),
        ]).ensure_one()

    def _assert_wallet(self, wallet, sent, desired, *, due, error=False):
        self.assertEqual(json.loads(wallet.cyclos_user_values_sent or "{}"), sent)
        self.assertEqual(json.loads(wallet.cyclos_user_values), desired)
        self.assertEqual(wallet.cyclos_user_sync_needed, due)
        self.assertFalse(wallet.cyclos_user_values_refused)
        self.assertEqual(bool(wallet.cyclos_user_sync_error), error)

    def test_due_wallet_edited_again_before_pass_sends_latest_once(self):
        plan, (wallet,) = self._running(("71", "First"))
        self._assert_wallet(wallet, {}, {"name": "First"}, due=True)
        fake = self._fake([wallet])
        wallet.partner_id.name = "Latest"
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            self._pass()
        self._assert_calls(fake, self._transfer("71", "Latest"))
        self.assertEqual(self._entry(wallet).state, "applied")
        self.assertEqual(self._entry(wallet).plan_id, plan)
        self._assert_wallet(wallet, {"name": "Latest"}, {"name": "Latest"}, due=False)

    def test_edit_between_build_and_send_stales_before_any_put(self):
        _plan, (wallet,) = self._running(("71", "Old preview"))
        fake = self._fake([wallet])
        Entry = type(self.env["cyclos.user.sync.preview.wallet"])
        original = Entry._apply

        def edit_before_apply(entry, **kwargs):
            self.assertEqual(json.loads(entry.values_snapshot), {"name": "Old preview"})
            wallet.partner_id.name = "New preview"
            return original(entry, **kwargs)

        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            with patch.object(Entry, "_apply", edit_before_apply):
                self._pass()
            self._assert_calls(fake, self._reads("71"))
            self.assertFalse(_plan.entry_ids)
            self._assert_wallet(wallet, {}, {"name": "New preview"}, due=True)
            self._pass()
        self._assert_calls(fake, self._reads("71") + self._transfer("71", "New preview"))
        self.assertEqual(self._entry(wallet).state, "applied")
        self._assert_wallet(wallet, {"name": "New preview"}, {"name": "New preview"}, due=False)

    def test_edit_inside_put_leaves_new_value_due_for_next_pass(self):
        _plan, (wallet,) = self._running(("71", "In flight"))
        fake = self._fake([wallet])

        def edit_during_put(remote_id):
            self.assertEqual(remote_id, "71")
            wallet.partner_id.name = "Edited during PUT"

        with patch(REQUEST_PATH, side_effect=self._http(fake, edit_during_put)):
            self._pass()
        self._assert_calls(fake, self._transfer("71", "In flight"))
        self.assertEqual(self._entry(wallet).state, "applied")
        self._assert_wallet(wallet, {"name": "In flight"}, {"name": "Edited during PUT"}, due=True)
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            self._pass()
        self._assert_calls(fake, self._transfer("71", "In flight") + self._transfer("71", "Edited during PUT", 2))
        attempts = wallet.alt_currency_id.cyclos_sync_plan_ids.entry_ids.sorted("id")
        self.assertEqual(attempts.mapped("state"), ["applied", "applied"])
        self.assertEqual([json.loads(entry.values_snapshot) for entry in attempts],
                         [{"name": "In flight"}, {"name": "Edited during PUT"}])
        self._assert_wallet(wallet, {"name": "Edited during PUT"}, {"name": "Edited during PUT"}, due=False)

    def test_wakeup_during_pass_does_not_start_second_runner_or_lose_work(self):
        plan, (first, second) = self._running(("71", "First"), ("72", "Remote"))
        fake = self._fake([first, second])
        second.cyclos_user_values_sent = json.dumps({"name": "Remote"})
        self._assert_wallet(second, {"name": "Remote"}, {"name": "Remote"}, due=False)

        def wake_during_put(remote_id):
            self.assertEqual(remote_id, "71")
            second.partner_id.name = "Newly due"
            self._pass()
            self.assertEqual(plan.entry_ids.wallet_id, first)

        with patch(REQUEST_PATH, side_effect=self._http(fake, wake_during_put)):
            self._pass()
        self._assert_calls(fake, self._transfer("71", "First"))
        self.assertEqual(self._entry(first).state, "applied")
        self._assert_wallet(first, {"name": "First"}, {"name": "First"}, due=False)
        self._assert_wallet(second, {"name": "Remote"}, {"name": "Newly due"}, due=True)
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            self._pass()
        self._assert_calls(fake, self._transfer("71", "First") + self._transfer("72", "Newly due"))
        self.assertEqual(self._entry(second).state, "applied")
        self._assert_wallet(second, {"name": "Newly due"}, {"name": "Newly due"}, due=False)

    def _ready(self, plan, wallet):
        entry = plan._make_preview(wallet, automatic=True).entry_ids
        entry._build()
        self.assertEqual(entry.state, "ready")
        return entry

    def test_next_pass_uses_changed_plan_definition(self):
        for change in ("domain", "mapping", "limit", "sequence", "automatic"):
            with self.subTest(change=change), self.cr.savepoint():
                self._check_definition_change(change)

    def _check_definition_change(self, change):
        suffix = str(("domain", "mapping", "limit", "sequence", "automatic").index(change))
        first_id, stale_id, extra_id = (suffix + str(n) for n in (71, 72, 73))
        plan, (first, stale, extra) = self._running(
            (first_id, "First"), (stale_id, "Before"), (extra_id, "Extra"),
            wallet_limit=1, sequence=10, ident=change,
        )
        fake = self._fake([first, stale, extra])
        later = self.env["cyclos.user.sync"]
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            self._pass()
            previous = self._ready(plan, stale)
            baseline = self._transfer(first_id, "First") + self._reads(stale_id)
            self._assert_calls(fake, baseline)
            if change == "domain":
                plan.wallet_domain = repr([("id", "=", extra.id)])
                expected, desired, due = self._transfer(extra_id, "Extra"), {}, False
            elif change == "mapping":
                plan.mapping_id.line_ids.value = 'partner_id.name + " edited"'
                expected, desired, due = self._transfer(first_id, "First edited", 2), {"name": "Before edited"}, True
            elif change == "limit":
                stale.partner_id.name = "After"
                plan.wallet_limit = 2
                expected = self._transfer(stale_id, "After") + self._transfer(extra_id, "Extra")
                desired, due = {"name": "After"}, False
            elif change == "sequence":
                mapping = plan.mapping_id.copy()
                mapping.line_ids.value = '"Second plan"'
                later = self._definition(plan.currency_id, automatic=True, sequence=20, wallet_limit=1,
                                         mapping_id=mapping.id, wallet_domain=repr([("id", "=", stale.id)]))
                ## The prior attempt has the previously winning value, not just an old sequence number.
                previous._workflow().state = "pending"
                previous._build()
                self.assertEqual(json.loads(previous.values_snapshot), {"name": "Second plan"})
                baseline += self._reads(stale_id)
                later.sequence = 5
                expected = self._transfer(stale_id, "Before") + self._transfer(extra_id, "Extra")
                desired, due = {"name": "Before"}, False
            else:
                plan.automatic = False
                expected, desired, due = [], {}, False
            self._pass()
            self._assert_calls(fake, baseline + expected)
            self.assertFalse(previous.exists())
            self._assert_wallet(stale, {} if due else desired, desired, due=due)
            if change in ("mapping", "limit", "sequence"):
                ## The abandoned scratch preview is not a reservation or retry.
                recovery = []
                if change == "mapping":
                    self._pass()
                    recovery += self._transfer(stale_id, "Before edited")
                    self._pass()
                    recovery += self._transfer(extra_id, "Extra edited")
                expected_name = {"mapping": "Before edited", "limit": "After", "sequence": "Before"}[change]
                self._assert_calls(fake, baseline + expected + recovery)
                self.assertEqual(self._entry(stale, state="applied").plan_id, later or plan)
                self._assert_wallet(stale, {"name": expected_name}, {"name": expected_name}, due=False)
            self.assertEqual(self._entry(first, state="applied", accepted_count=1, values_snapshot='{"name": "First"}').plan_id,
                             plan)
            if change == "automatic":
                self._assert_wallet(extra, {}, {}, due=False)
            elif change == "mapping":
                self._assert_wallet(extra, {"name": "Extra edited"}, {"name": "Extra edited"}, due=False)
            else:
                self._assert_wallet(extra, {"name": "Extra"}, {"name": "Extra"}, due=False)
            plan.automatic = False
            if later:
                later.automatic = False

    def test_overlapping_plans_merge_fields_and_each_use_their_own_slot(self):
        first, (shared, second_only) = self._running(("71", "First"), ("72", "Second"), wallet_limit=1)
        currency = first.currency_id
        currency.cyclos_user_mapping_id.line_ids = [(0, 0, {"name": "city", "value": '"Nantes"'})]
        mapping = self.env["cyclos.user.mapping"].create({
            "currency_id": currency.id, "name": "Second mapping", "line_ids": [
                (0, 0, {"name": "name", "value": '"Winner"'}),
                (0, 0, {"name": "other", "value": '"Second field"'}),
            ],
        })
        second = self._definition(currency, automatic=True, mapping_id=mapping.id, sequence=20, wallet_limit=1)
        fake = self._fake([shared, second_only])
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            self._pass()
        merged = {"name": "Winner", "city": "Nantes", "other": "Second field"}
        self._assert_calls(fake, self._transfer("71", "Winner", city="Nantes", other="Second field")
                           + self._transfer("72", "Winner", city="Nantes", other="Second field"))
        for wallet, owner in ((shared, first), (second_only, second)):
            entry = self._entry(wallet)
            self.assertEqual((entry.plan_id, entry.state, entry.automatic, entry.accepted_count), (owner, "applied", True, 1))
            self.assertEqual({line.name: line.source_plan_id for line in entry.line_ids},
                             {"name": second, "city": first, "other": second})
            self.assertEqual({line.name: line.expression for line in entry.line_ids},
                             {"name": '"Winner"', "city": '"Nantes"', "other": '"Second field"'})
            self._assert_wallet(wallet, merged, merged, due=False)

    def test_manual_apply_refused_inside_pass_then_reconciled_by_running_plan(self):
        running, (wallet,) = self._running(("71", "Automatic"))
        manual_mapping = running.mapping_id.copy()
        manual_mapping.line_ids.value = '"Manual"'
        manual = self._definition(running.currency_id, mapping_id=manual_mapping.id,
                                  wallet_domain=repr([("id", "=", wallet.id)]))
        fake = self._fake([wallet])
        wallet.cyclos_user_values_sent = json.dumps({"name": "Automatic"})
        fake.edit_data["71"] = self._body("Automatic")
        self._assert_wallet(wallet, {"name": "Automatic"}, {"name": "Automatic"}, due=False)
        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            manual = self._open_preview(manual)
        self._assert_calls(fake, self._reads("71"))
        Plan = type(running)
        run = Plan._run_queue

        def apply_during_pass(plans, batch):
            with self.assertRaisesRegex(UserError, "A synchronization pass is running"):
                manual.action_apply()
            self._assert_calls(fake, self._reads("71"))
            self.assertEqual((manual.state, manual.entry_ids.state), ("ready", "ready"))
            return run(plans, batch)

        with patch(REQUEST_PATH, side_effect=self._http(fake)):
            with patch.object(Plan, "_run_queue", apply_during_pass):
                self._pass()
            manual.action_apply()
            baseline = self._transfer("71", "Manual")
            self._assert_calls(fake, baseline)
            self.assertEqual((manual.state, manual.entry_ids.state), ("done", "applied"))
            self._assert_wallet(wallet, {"name": "Manual"}, {"name": "Automatic"}, due=True)
            self._pass()
        self._assert_calls(fake, baseline + self._transfer("71", "Automatic", 2))
        self.assertEqual(self._entry(wallet, automatic=True).state, "applied")
        self._assert_wallet(wallet, {"name": "Automatic"}, {"name": "Automatic"}, due=False)

    def test_midpass_outage_defers_only_its_currency(self):
        down, (first, missing, deferred) = self._running(("71", "First"), ("72", "Missing"), ("73", "Deferred"), sequence=5)
        up, (other,) = self._running(("81", "Other currency"), ident="other", sequence=10)
        up.currency_id.cyclos_server_url = "https://other.example.test/api"
        fake = self._fake([first, missing, deferred, other])
        request = self._http(fake)

        def outage(method, url, **kwargs):
            if method == "get" and url.endswith("/72/group"):
                fake.calls.append((method, url, kwargs))
                raise requests.ConnectionError("Cyclos offline")
            return request(method, url, **kwargs)

        with patch(REQUEST_PATH, side_effect=outage):
            self._pass()
        first_pass = self._transfer("71", "First") + [("get", "/72/group", None)] + self._transfer("81", "Other currency")
        self._assert_calls(fake, first_pass)
        for wallet, state, plan, value, sent in ((first, "applied", down, "First", True),
                                                  (missing, None, down, "Missing", False),
                                                  (deferred, None, down, "Deferred", False),
                                                  (other, "applied", up, "Other currency", True)):
            if state:
                self.assertEqual((self._entry(wallet).state, self._entry(wallet).plan_id), (state, plan))
            else:
                self.assertNotIn(wallet, plan.entry_ids.wallet_id)
            self._assert_wallet(wallet, {"name": value} if sent else {}, {"name": value}, due=not sent,
                                error=wallet == missing)
        with patch(REQUEST_PATH, side_effect=request):
            self._pass()
        self._assert_calls(fake, first_pass + self._transfer("73", "Deferred") + self._transfer("72", "Missing"))
        for wallet, value in ((missing, "Missing"), (deferred, "Deferred")):
            self.assertEqual(self._entry(wallet).state, "applied")
            self._assert_wallet(wallet, {"name": value}, {"name": value}, due=False)
