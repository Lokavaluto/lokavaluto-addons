import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError, ValidationError

from .common import MEMBERS, REQUEST_PATH, FakeCyclosUsers, add_group_rule
from .test_cyclos_user_fields import CyclosUserFieldsCase
from .test_cyclos_user_fields_defaults import DEFAULT_NAMES

## Fields of the wallet that the default lines read.
DEFAULT_PATHS = {
    f"partner_id.{name}"
    for name in ("name", "email", "street", "street2", "zip", "city", "partner_latitude", "partner_longitude")
}


class TestCyclosMapping(CyclosUserFieldsCase):
    def _new_currency(self, ident):
        return self.env["res.alt.currency"].create({
            "name": f"Currency {ident}",
            "ident": ident,
            "engine": "cyclos",
            "currency_unit_product_id": self.env.ref(
                "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
            ).id,
            "cyclos_server_url": "https://cyclos.example.test/api",
            "cyclos_web_url": "https://cyclos.example.test",
        })

    def _mapping(self, currency, *lines):
        return self.env["cyclos.user.mapping"].create({
            "name": "Alternative",
            "currency_id": currency.id,
            "line_ids": [Command.create(line) for line in lines],
        })

    def test_default_mapping_is_elected(self):
        currency = self._new_currency("defaults")
        mapping = currency.cyclos_user_mapping_id
        self.assertEqual(mapping.currency_id, currency)
        self.assertEqual(mapping.name, currency.name)
        self.assertEqual(mapping.line_ids.mapped("name"), DEFAULT_NAMES)

    def test_copy_preserves_order_and_groups_and_uniqueness_is_per_mapping(self):
        currency = self._new_currency("copy")
        group = add_group_rule(currency).cyclos_group_id
        mapping = self._mapping(
            currency,
            {"name": "name", "value": "partner_id.name", "sequence": 20},
            {"name": "name", "value": '"Member"', "sequence": 5,
             "group_ids": [Command.set(group.ids)]},
        )
        copied = mapping.copy()
        self.assertEqual(copied.name, "Alternative (copy)")
        self.assertEqual(copied.currency_id, currency)
        self.assertFalse(copied.line_ids & mapping.line_ids)
        ## Read the persisted table order, not the creation order of the commands.
        copied.invalidate_recordset(["line_ids"])
        self.assertEqual(copied.line_ids.mapped("sequence"), [5, 20])
        self.assertEqual(copied.line_ids.mapped("value"), ['"Member"', "partner_id.name"])
        self.assertEqual(copied.line_ids[0].group_ids, group)
        self.assertFalse(copied.line_ids[1].group_ids)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            copied.line_ids[0].copy()

    def test_creation_uses_only_the_elected_mapping(self):
        currency = self._new_currency("create")
        add_group_rule(currency)
        currency.cyclos_user_mapping_id = self._mapping(
            currency, {"name": "name", "value": '"Elected name"'}
        )
        partner = self.env["res.partner"].create({
            "name": "Holder", "email": "new@example.test", "street": "1 rue X",
        })
        cyclos = FakeCyclosUsers()
        with patch(REQUEST_PATH, side_effect=cyclos):
            partner._cyclos_add_user(currency)
        (payload,) = cyclos.sent("post", "/users")
        self.assertEqual(payload["name"], "Elected name")
        self.assertNotIn("email", payload)
        self.assertNotIn("addresses", payload)

    def test_creation_refuses_without_an_elected_mapping(self):
        currency = self._new_currency("unmapped")
        add_group_rule(currency)
        currency.cyclos_user_mapping_id = False
        partner = self.env["res.partner"].create({
            "name": "Holder", "email": "new@example.test",
        })
        with patch(REQUEST_PATH) as request:
            with self.assertRaisesRegex(UserError, "Mapping used to create wallets"):
                partner._cyclos_add_user(currency)
            request.assert_not_called()

    def test_only_running_plan_mapping_edits_recompute_wallets(self):
        currency = self._new_currency("watched")
        add_group_rule(currency)
        elected = self._mapping(currency, {"name": "city", "value": "partner_id.city"})
        other = self._mapping(currency, {"name": "city", "value": '"Elsewhere"'})
        currency.cyclos_user_mapping_id = elected
        plan = self._definition(currency, automatic=True)
        wallet = self._wallet(currency, zip="44000")
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Nantes"})
        self.env.flush_all()
        with patch.object(type(wallet), "_compute_cyclos_user_values", autospec=True) as compute:
            other.line_ids.value = '"Still elsewhere"'
            self.env.flush_all()
            compute.assert_not_called()
        elected.line_ids.value = "partner_id.zip"
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "44000"})
        currency.cyclos_user_mapping_id = other
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "44000"})
        plan.mapping_id = other
        self.assertEqual(json.loads(wallet.cyclos_user_values), {"city": "Still elsewhere"})

    def _run_mapping_migration(self, version):
        directory = Path(__file__).resolve().parents[1] / "migrations" / "16.0.1.14.0"
        for phase in ("pre", "post"):
            spec = importlib.util.spec_from_file_location(
                f"mapping_{phase}_migration", directory / f"{phase}-migrate.py"
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.migrate(self.env.cr, version)

    def test_migration_preserves_rows_and_backfills_defaults_by_version(self):
        for version in ("16.0.1.13.0", "16.0.1.7.0"):
            with self.subTest(version=version):
                self._check_mapping_migration(version)

    def _check_mapping_migration(self, version):
        currency = self._new_currency(f"migrated{version}")
        empty = self._new_currency(f"empty{version}")
        add_group_rule(currency)
        group = currency._cyclos_group(MEMBERS)
        currency.cyclos_user_mapping_id.line_ids = [
            Command.clear(),
            Command.create({"name": "city", "value": "partner_id.city", "sequence": 4}),
            Command.create({"name": "name", "value": '"Member"', "sequence": 3,
                            "group_ids": [Command.set(group.ids)]}),
        ]
        empty.cyclos_user_mapping_id.line_ids = [Command.clear()]
        wallet = self._wallet(currency, cyclos_id=version)
        currency.active = False
        before_lines = currency.cyclos_user_mapping_id.line_ids
        fields = ["id", "sequence", "name", "value", "group_ids"]
        before = before_lines.read(fields)
        self.env.flush_all()
        cr = self.env.cr
        cr.execute("SELECT to_jsonb(w) FROM res_partner_backend w WHERE id = %s", (wallet.id,))
        before_wallet, = cr.fetchone()
        ## Stage the old shape on real rows without changing the relation table.
        cr.execute("ALTER TABLE res_alt_currency_cyclos_user_field ALTER mapping_id DROP NOT NULL")
        cr.execute("UPDATE res_alt_currency_cyclos_user_field SET mapping_id = NULL WHERE id IN %s",
                   (tuple(before_lines.ids),))
        cr.execute("UPDATE res_alt_currency SET cyclos_user_mapping_id = NULL WHERE id IN %s",
                   (tuple((currency | empty).ids),))
        with patch(REQUEST_PATH) as request:
            self._run_mapping_migration(version)
            request.assert_not_called()
        cr.execute("SELECT to_jsonb(w) FROM res_partner_backend w WHERE id = %s", (wallet.id,))
        self.assertEqual(cr.fetchone(), (before_wallet,))
        cr.execute("SELECT attnotnull FROM pg_attribute WHERE attrelid = "
                   "'res_alt_currency_cyclos_user_field'::regclass AND attname = 'mapping_id'")
        self.assertEqual(cr.fetchone(), (True,))
        self.env.invalidate_all(flush=False)
        mapping = currency.cyclos_user_mapping_id
        self.assertEqual(mapping.name, currency.name)
        self.assertEqual(mapping.line_ids[:2].read(fields), before)
        expected = DEFAULT_NAMES if version == "16.0.1.7.0" else ["name"]
        self.assertCountEqual(mapping.line_ids.mapped("name"), ["city", *expected])
        self.assertEqual(empty.cyclos_user_mapping_id.line_ids.mapped("name"), DEFAULT_NAMES)
        self.assertEqual(empty._cyclos_watched_paths(), DEFAULT_PATHS)
        if version == "16.0.1.7.0":
            self.assertEqual(currency._cyclos_watched_paths(), DEFAULT_PATHS)
