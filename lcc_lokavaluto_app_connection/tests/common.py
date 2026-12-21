from unittest.mock import Mock, patch

from odoo.exceptions import AccessError
from odoo.modules.migration import load_script
from odoo.modules.module import get_resource_path

from ..datamodel.partner_info import PartnerCheckTransaction, PartnerSearchInfo


def as_new_request(env):
    """Forget what the test read or wrote as superuser.

    A test runs in a single transaction: the ORM cache then serves the
    field values to any user, without checking access rights nor record
    rules.  A real request starts with an empty cache: call this before
    acting as a user whose rights are being tested.
    """
    env.flush_all()
    env.invalidate_all()


class WalletContactTestMixin:
    """Shared scenarios for backend contact endpoints.

    Subclasses provide wallet_type, identifier_field, contact_params_class,
    and address, and inherit TransactionComponentCase.
    """

    def setUp(self):
        super().setUp()
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create({
            "name": "Contact test currency",
            "ident": "contact-test",
            "engine": self.wallet_type,
            "currency_unit_product_id": product.id,
        })
        self.owner = self.env["res.users"].create({
            "name": "Contact Owner",
            "login": f"{self.wallet_type}-contact-owner",
            "groups_id": [(6, 0, [self.env.ref("base.group_portal").id])],
        })
        self.other_owner = self.env["res.users"].create({
            "name": "Other Contact Owner",
            "login": f"{self.wallet_type}-other-contact-owner",
        })

    def _make_wallet(self, owner, active=True, address=None):
        address = address or self.address
        return self.env["res.wallet"].create({
            "name": f"{self.wallet_type}:{address}",
            "alt_currency_id": self.currency.id,
            "partner_id": owner.partner_id.id,
            "ident": address,
            self.identifier_field: address,
            "active": active,
        })

    def _contact(self, addresses):
        collection = (
            self.env["lokavaluto.private.services"].with_user(self.owner).browse(1)
        )
        with collection.work_on("res.wallet") as work:
            service = work.component(usage=self.wallet_type)
            return service.contact(self.contact_params_class(addresses=addresses))

    def _assert_owner(
        self, result, owner, wallet_label="", wallet_has_siblings=False
    ):
        self.assertTrue(owner.partner_id.public_name)
        self.assertEqual(result[self.address], {
            "partner_id": owner.partner_id.id,
            "public_name": owner.partner_id.public_name,
            "wallet_label": wallet_label,
            "wallet_has_siblings": wallet_has_siblings,
        })

    def test_owner_with_several_wallets_is_told(self):
        """The app names a wallet only when its owner has several."""
        self._make_wallet(self.owner).status = "active"
        self._assert_owner(self._contact([self.address]), self.owner)

        self._make_wallet(self.owner, address="second-address").status = "active"
        self._assert_owner(
            self._contact([self.address]), self.owner, wallet_has_siblings=True
        )

    def test_wallet_name_of_active_and_archived_wallets(self):
        """The public wallet name tells apart the wallets of one owner."""
        wallet = self._make_wallet(self.owner)
        wallet.label = "Shop"
        self._assert_owner(self._contact([self.address]), self.owner, "Shop")

        wallet.active = False
        self._assert_owner(self._contact([self.address]), self.owner, "Shop")

    def test_active_wallet_name(self):
        self._make_wallet(self.owner)
        self._assert_owner(self._contact([self.address]), self.owner)

    def test_archived_wallet_name_without_restoring_wallet(self):
        wallet = self._make_wallet(self.owner)
        wallet.active = False

        result = self._contact([self.address, "unknown-address"])

        self.assertEqual(set(result), {self.address})
        self._assert_owner(result, self.owner)
        self.assertFalse(wallet.active)
        self.assertNotIn(wallet, self.owner.partner_id.lcc_backend_ids)
        self.assertNotIn(
            wallet, self.owner.partner_id.get_wallets_by_currency_type(self.wallet_type)
        )

    def test_active_owner_wins_over_archived_owner(self):
        active_wallet = self._make_wallet(self.owner)
        self._make_wallet(self.other_owner, active=False)
        self._assert_owner(self._contact([self.address]), self.owner)

        # Also cover an active registration newer than the archived records.
        active_wallet.active = False
        self._make_wallet(self.other_owner)
        self._assert_owner(self._contact([self.address]), self.other_owner)

    def test_latest_archived_owner_is_used_when_all_are_archived(self):
        self._make_wallet(self.owner, active=False)
        self._make_wallet(self.other_owner, active=False)
        self._assert_owner(self._contact([self.address]), self.other_owner)

    def test_unknown_address(self):
        self._make_wallet(self.owner, active=False)
        self.assertEqual(self._contact(["unknown-address"]), {})

    def test_empty_addresses(self):
        self._make_wallet(self.owner, active=False)
        self.assertEqual(self._contact([]), {})

    def test_archived_partner_is_not_exposed(self):
        self._make_wallet(self.other_owner, active=False)
        self.other_owner.active = False
        self.other_owner.partner_id.active = False
        self.assertEqual(self._contact([self.address]), {})


class PortalPartnerAccessTestMixin:
    """A self-signed-up portal user only reaches other members through the API.

    Subclasses provide wallet_type, identifier_field and status_field, the
    module versions before (legacy_version) and after (migration_version) the
    migration removing the legacy portal rule, and inherit
    TransactionComponentCase.
    """

    PRIVATE_FIELDS = ["name", "email", "phone", "street", "city", "comment"]

    def setUp(self):
        super().setUp()
        ## Self-signup is what lets anyone create a portal account.
        self.env["ir.config_parameter"].set_param(
            "auth_signup.invitation_scope", "b2c"
        )
        product = self.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        self.currency = self.env["res.alt.currency"].create({
            "name": "Portal access test currency",
            "ident": "portal-access-test",
            "engine": self.wallet_type,
            "currency_unit_product_id": product.id,
        })
        self.backend_key = f"{self.wallet_type}:{self.currency.ident}"
        ## Restriction rules of the database would filter the recipients.
        self.env["wallet.restriction.rule"].search([]).write({"active": False})

    ## Helpers

    def _signup(self, login):
        return self.env["res.users"]._signup_create_user({
            "name": login.capitalize(),
            "login": f"{login}@signup.example",
            "email": f"{login}@signup.example",
        })

    def _make_member(self, name, address):
        user = self.env["res.users"].create({
            "name": name,
            "login": f"{address}@member.example",
            "email": f"{address}@member.example",
            "groups_id": [(6, 0, [self.env.ref("base.group_portal").id])],
        })
        user.partner_id.write({
            "phone": "+33 6 00 00 00 00",
            "street": "1 rue Privee",
            "city": "Private City",
            "comment": "private note",
        })
        self._make_wallet(user, address)
        return user

    def _make_wallet(self, user, address):
        return self.env["res.wallet"].create({
            "name": f"{self.wallet_type}:{address}",
            "alt_currency_id": self.currency.id,
            "partner_id": user.partner_id.id,
            "ident": address,
            self.identifier_field: address,
            self.status_field: "active",
        })

    def _partner_service(self, user):
        as_new_request(self.env)
        collection = (
            self.env["lokavaluto.private.services"].with_user(user).browse(1)
        )
        with collection.work_on("res.wallet") as work:
            return work.component(usage="partner")

    def _member_partners(self, member):
        partner = member.partner_id
        self.assertTrue(partner.public_profile_id)
        return partner | partner.public_profile_id

    def _legacy_rule_xmlid(self):
        return (
            f"lcc_{self.wallet_type}_base",
            f"res_partner_portal_{self.wallet_type}_rule",
        )

    def _migrate(self):
        """Run the module migration as an upgrade from ``legacy_version``."""
        module, _name = self._legacy_rule_xmlid()
        path = get_resource_path(
            module, "migrations", self.migration_version, "post-migrate.py"
        )
        self.assertTrue(
            path, f"no {module} migration script for {self.migration_version}"
        )
        script = load_script(path, f"{module}_post_migrate")
        script.migrate(self.env.cr, self.legacy_version)

    ## Upgrade of existing databases

    def test_migration_removes_legacy_portal_partner_rule(self):
        """Existing databases hold the legacy rule, created ``noupdate``."""
        module, name = self._legacy_rule_xmlid()
        rule = self.env["ir.rule"].create({
            "name": "res_partner: portal/public: read/write access on "
            f"{self.wallet_type} partner",
            "model_id": self.env.ref("base.model_res_partner").id,
            "domain_force": (
                f"['|', ('lcc_backend_ids.type', '=', '{self.wallet_type}'),"
                f" ('contact_id.lcc_backend_ids.type', '=', '{self.wallet_type}')]"
            ),
            "groups": [(4, self.env.ref("base.group_portal").id)],
            "perm_create": False,
            "perm_unlink": False,
        })
        self.env["ir.model.data"].create({
            "module": module,
            "name": name,
            "model": "ir.rule",
            "res_id": rule.id,
            "noupdate": True,
        })
        standard_rule = self.env.ref("base.res_partner_portal_public_rule")

        self._migrate()

        self.assertFalse(rule.exists())
        self.assertFalse(self.env["ir.model.data"].search([
            ("module", "=", module),
            ("name", "=", name),
        ]))
        self.assertTrue(standard_rule.exists())

    def test_migration_tolerates_missing_legacy_portal_partner_rule(self):
        """An administrator may have deleted the legacy rule already."""
        module, name = self._legacy_rule_xmlid()
        self.assertFalse(
            self.env.ref(f"{module}.{name}", raise_if_not_found=False)
        )

        self._migrate()

    ## What a portal user must not do

    def test_portal_cannot_find_nor_read_other_member(self):
        member = self._make_member("Member Alice", "a11ce")
        attacker = self._signup("mallory")
        as_new_request(self.env)
        Partner = self.env["res.partner"].with_user(attacker)
        for partner in self._member_partners(member):
            with self.subTest(partner=partner.partner_profile.ref):
                self.assertFalse(Partner.search([("id", "=", partner.id)]))
                with self.assertRaises(AccessError):
                    partner.with_user(attacker).read(self.PRIVATE_FIELDS)

    def test_portal_cannot_write_other_member(self):
        member = self._make_member("Member Alice", "a11ce")
        attacker = self._signup("mallory")
        as_new_request(self.env)
        for partner in self._member_partners(member):
            with self.subTest(partner=partner.partner_profile.ref):
                with self.assertRaises(AccessError):
                    partner.with_user(attacker).write(
                        {"email": "mallory@evil.example"}
                    )
        self.assertEqual(member.email, "a11ce@member.example")

    def test_portal_cannot_write_own_partner_directly(self):
        """Portal pages edit the own partner through their controllers."""
        attacker = self._signup("mallory")
        with self.assertRaises(AccessError):
            attacker.partner_id.with_user(attacker).write({"comment": "direct"})

    ## What a portal member still does

    def test_portal_reads_own_partner(self):
        attacker = self._signup("mallory")
        rows = attacker.partner_id.with_user(attacker).read(["email"])
        self.assertEqual(rows[0]["email"], "mallory@signup.example")

    def test_portal_gets_member_profile(self):
        member = self._make_member("Member Alice", "a11ce")
        payer = self._make_member("Payer Bob", "b0b")
        result = self._partner_service(payer).get(member.partner_id.id)
        self.assertEqual(result["id"], member.partner_id.id)
        self.assertEqual(result["name"], "Member Alice")

    def test_portal_gets_recipient_by_uri(self):
        member = self._make_member("Member Alice", "a11ce")
        payer = self._make_member("Payer Bob", "b0b")
        params = {
            "data": {"rp": member.partner_id.id, "rpb": f"{self.wallet_type}:a11ce"},
            "backend_keys": [self.backend_key],
        }
        with patch(
            "odoo.addons.lcc_lokavaluto_app_connection.services"
            ".partner_services.request",
            Mock(params=params),
        ):
            result = self._partner_service(payer).search_recipient_by_uri()
        self.assertEqual(result["id"], member.partner_id.id)
        self.assertEqual(result["monujo_backends"], {self.backend_key: ["a11ce"]})

    def test_portal_searches_recipients(self):
        member = self._make_member("Member Alice", "a11ce")
        payer = self._make_member("Payer Bob", "b0b")
        result = self._partner_service(payer).search_recipients(
            PartnerSearchInfo(value="Alice", backend_keys=[self.backend_key])
        )
        self.assertEqual(
            [row["id"] for row in result["rows"]], [member.partner_id.id]
        )

    def test_portal_toggles_favorite(self):
        member = self._make_member("Member Alice", "a11ce")
        payer = self._make_member("Payer Bob", "b0b")
        self._partner_service(payer).new_toggle_favorite(member.partner_id.id)
        self.assertIn(payer, member.partner_id.favorite_user_ids)

    def test_portal_restriction_rule_sees_recipient_partner(self):
        """Admin restriction domains may filter on the recipient's partner."""
        member = self._make_member("Member Alice", "a11ce")
        payer = self._make_member("Payer Bob", "b0b")
        self.env["wallet.restriction.rule"].create({
            "name": "Only to Alice",
            "sender_wallet_domain": "",
            "recipient_wallet_domain": "[('partner_id.name', '=', 'Member Alice')]",
        })
        allowed = self._partner_service(payer).is_transaction_allowed(
            PartnerCheckTransaction(
                sender_wallet_ident=f"{self.wallet_type}:b0b",
                recipient_wallet_ident=f"{self.wallet_type}:a11ce",
            )
        )
        self.assertTrue(allowed)
