import importlib.util
import json
import os
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .test_cyclos_user_fields import (
    PROFESSIONAL,
    REQUEST_PATH,
    CyclosUserFieldsCase,
    FakeCyclosUsers,
)

SYNC_CRON = "lcc_cyclos_base.ir_cron_cyclos_sync_user_fields"
## Cyclos user as ``GET /users/{id}/data-for-edit`` returns it.
CYCLOS_USER = {
    "name": "n",
    "username": "u",
    "email": "e",
    "customValues": {},
    "version": 1,
}


## Odoo watches new fields once its registry is loaded: after installation.
@tagged("post_install", "-at_install")
class TestCyclosUserFieldsSync(CyclosUserFieldsCase):
    """Automatic sending of the computed fields when they change."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self._forget_watched_paths)

    def _forget_watched_paths(self):
        """Give the registry back the dependencies of the database before
        the test, the test transaction being rolled back afterwards."""
        self.env.flush_all()
        self.cr.execute("UPDATE res_alt_currency SET cyclos_user_paths = NULL")
        self.registry.setup_models(self.cr)

    def _commit(self):
        """Do what Odoo does at commit time, without committing."""
        self.env.cr.flush()

    def _synced_wallet(self, mapping, cyclos_id="77", **partner_values):
        """Return a wallet whose computed fields Cyclos already has."""
        currency = self._currency(mapping)
        self._definition(currency, automatic=True)
        wallet = self._wallet(currency, cyclos_id=cyclos_id, **partner_values)
        wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)
        return wallet

    def _triggers(self):
        cron = self.env.ref(SYNC_CRON)
        return self.env["ir.cron.trigger"].search([("cron_id", "=", cron.id)])

    def _run_cron(self, cyclos):
        with patch(REQUEST_PATH, side_effect=cyclos):
            self.env["res.partner.backend"]._cron_cyclos_sync_user_fields()

    ## Detecting changes

    def test_change_of_a_field_read_marks_the_wallet_and_wakes_the_cron(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        triggers = self._triggers()
        wallet.partner_id.city = "Lyon"
        self._commit()
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Lyon"})
        self.assertTrue(self._triggers() - triggers)

    def test_change_of_a_field_not_read_marks_nothing(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        wallet.partner_id.street = "1 rue X"
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_change_without_running_plan_does_not_mark_wallet_or_wake_cron(self):
        currency = self._currency({"city": "partner_id.city"})
        wallet = self._wallet(currency)
        wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        self._commit()
        triggers = self._triggers()
        wallet.partner_id.city = "Lyon"
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)
        self.assertEqual(self._triggers(), triggers)

    def test_internal_contact_write_recomputes_restricted_sync_values(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        clerk = self.env["res.users"].with_context(no_reset_password=True).create(
            {
                "name": "Clerk",
                "login": "sync-clerk@example.test",
                "groups_id": [(6, 0, (self.env.ref("base.group_user")
                                      | self.env.ref("base.group_partner_manager")).ids)],
            }
        )
        wallet.partner_id.with_user(clerk).city = "Lyon"
        self._commit()
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Lyon"})
        self.assertTrue(wallet.with_user(clerk).read(["cyclos_user_sync_needed"])[0]["cyclos_user_sync_needed"])

    def test_change_leaving_the_values_unchanged_marks_nothing(self):
        wallet = self._synced_wallet({"has_city": '"yes" if partner_id.city else "no"'})
        wallet.partner_id.city = "Lyon"
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_change_of_group_recomputes_the_values(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        currency = wallet.alt_currency_id
        professional = currency._cyclos_group(PROFESSIONAL)
        currency.cyclos_user_mapping_id.write(
            {
                "line_ids": [
                    (0, 0, {"name": "pro", "value": '"yes"', "group_ids": [(6, 0, professional.ids)]})
                ]
            }
        )
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)
        wallet.cyclos_group_id = professional
        self._commit()
        self.assertEqual(
            json.loads(wallet.cyclos_user_values), {"city": "Nantes", "pro": "yes"}
        )
        self.assertTrue(wallet.cyclos_user_sync_needed)

    def test_change_through_a_relation_is_detected(self):
        company = self.env["res.partner"].create(
            {"name": "Company", "is_company": True, "city": "Paris"}
        )
        wallet = self._synced_wallet(
            {"city": "partner_id.parent_id.city"}, parent_id=company.id
        )
        company.city = "Rome"
        self._commit()
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Rome"})
        self.assertTrue(wallet.cyclos_user_sync_needed)

    def test_field_read_in_a_branch_taken_later_gets_watched(self):
        wallet = self._synced_wallet(
            {"city": "partner_id.parent_id.city if partner_id.parent_id else partner_id.city"}
        )
        self.assertNotIn(
            "partner_id.parent_id.city", wallet.alt_currency_id.cyclos_user_paths
        )
        company = self.env["res.partner"].create(
            {"name": "Company", "is_company": True, "city": "Paris"}
        )
        wallet.partner_id.parent_id = company
        self._commit()
        wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        self._commit()
        company.city = "Rome"
        self._commit()
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Rome"})
        self.assertTrue(wallet.cyclos_user_sync_needed)

    def test_mapping_change_recomputes_the_wallets_and_watched_fields(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        currency = wallet.alt_currency_id
        currency.cyclos_user_mapping_id.line_ids.value = "partner_id.zip"
        self._commit()
        self.assertEqual(currency.cyclos_user_paths.split(), ["partner_id.zip"])
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": ""})
        self.assertTrue(wallet.cyclos_user_sync_needed)
        wallet.cyclos_user_values_sent = wallet.cyclos_user_values
        wallet.partner_id.city = "Lyon"
        self._commit()
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_mapping_reading_a_field_that_cannot_be_watched_is_refused(self):
        currency = self._currency()
        self._definition(currency, automatic=True)
        self._wallet(currency)
        with self.assertRaisesRegex(UserError, r"partner_id\.self"):
            currency.cyclos_user_mapping_id.write(
                {"line_ids": [(0, 0, {"name": "city", "value": "partner_id.self.city"})]}
            )

    def test_failing_evaluation_does_not_block_saving(self):
        wallet = self._synced_wallet({"ratio": "1 / len(partner_id.child_ids) if partner_id.city else 0"})
        wallet.partner_id.city = "Lyon"
        self._commit()
        self.assertEqual(wallet.partner_id.city, "Lyon")
        self.assertIn("ratio", wallet.cyclos_user_values_error)
        self.assertFalse(wallet.cyclos_user_sync_needed)

    def test_created_wallet_is_not_sent_again(self):
        currency = self._currency({"name": "partner_id.name", "city": "partner_id.city"})
        partner = self.env["res.partner"].create(
            {"name": "New holder", "email": "new@example.test", "city": "Nantes"}
        )
        with patch(REQUEST_PATH, side_effect=FakeCyclosUsers()):
            partner._cyclos_add_user(currency)
        self._commit()
        self.assertFalse(partner.lcc_backend_ids.cyclos_user_sync_needed)

    def test_fields_read_are_watched_before_the_sending_action_exists(self):
        """As when the module is installed or updated: Odoo computes the
        fields of existing wallets before loading its scheduled actions."""
        module, name = SYNC_CRON.split(".")
        self.env.ref(SYNC_CRON).unlink()
        self.env["ir.model.data"].search(
            [("module", "=", module), ("name", "=", name)]
        ).unlink()
        currency = self._currency({"city": "partner_id.city"})
        self._definition(currency, automatic=True)
        wallet = self._wallet(currency)
        self._commit()
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertEqual(currency.cyclos_user_paths, "partner_id.city")

    ## Sending

    def test_cron_sends_marked_wallets(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        wallet.partner_id.city = "Lyon"
        self._commit()
        cyclos = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        self._run_cron(cyclos)
        (sent,) = cyclos.sent("put", "/users/77")
        self.assertEqual(sent["customValues"], {"city": "Lyon"})
        self.assertFalse(wallet.cyclos_user_sync_needed)
        entry = self.env["cyclos.user.sync.entry"].search([("wallet_id", "=", wallet.id)]).ensure_one()
        self.assertEqual((entry.automatic, entry.state), (True, "applied"))
        self.assertEqual(entry._request_data(), [
            {"method": "PUT", "entrypoint": "/users/77", "data": sent},
        ])

    def test_refused_values_are_recorded_and_not_sent_again(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        wallet.partner_id.city = "Lyon"
        self._commit()
        cyclos = FakeCyclosUsers(edit_data={"77": CYCLOS_USER}, refuse={"77"})
        messages = wallet.message_ids
        self._run_cron(cyclos)
        self._run_cron(cyclos)
        self.assertEqual(len(cyclos.sent("put", "/users/77")), 1)
        self.assertIn("refused", wallet.cyclos_user_sync_error)
        self.assertEqual(len(wallet.message_ids - messages), 1)
        wallet.partner_id.city = "Brest"
        self._commit()
        self.assertTrue(wallet.cyclos_user_sync_needed)

    def test_values_not_sent_when_cyclos_is_unreachable_stay_marked(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        wallet.partner_id.city = "Lyon"
        self._commit()
        self._run_cron(FakeCyclosUsers(unreachable=True))
        self.assertTrue(wallet.cyclos_user_sync_needed)
        self.assertIn("unreachable", wallet.cyclos_user_sync_error)

    def test_refusal_names_the_holder_and_the_single_field(self):
        wallet = self._synced_wallet({"secret": '"x"'})
        cyclos = FakeCyclosUsers(edit_data={"77": CYCLOS_USER})
        ## The database may have only the language being tested active.
        self.env["res.lang"]._activate_lang("en_US")
        with patch(REQUEST_PATH, side_effect=cyclos):
            entry = self._preview_wallet(wallet.with_context(lang="en_US"))
        self.assertEqual(entry.state, "refused")
        self.assertRegex(entry.error, r"the field secret of the user of Holder")

    ## Module update

    def test_update_to_automatic_sync_sends_nothing(self):
        wallet = self._synced_wallet({"city": "partner_id.city"})
        wallet.cyclos_user_values_sent = False
        self._commit()
        self.assertTrue(wallet.cyclos_user_sync_needed)
        path = os.path.join(
            os.path.dirname(__file__), "..", "migrations", "16.0.1.6.0", "post-migrate.py"
        )
        spec = importlib.util.spec_from_file_location("post_migrate_16_0_1_6_0", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.migrate(self.env.cr, "16.0.1.5.0")
        self.assertFalse(wallet.cyclos_user_sync_needed)
