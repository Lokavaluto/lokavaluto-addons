# Copyright 2026 Lokavaluto
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

from lxml import etree

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestDynamicContractUpdate(TransactionCase):
    """Behaviour of the allocation contract line alignment."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.partner = cls.env["res.partner"].create(
            {"name": "Allocation member"}
        )
        cls.unit_product = cls.env.ref(
            "lcc_lokavaluto_app_connection.product_product_numeric_lcc"
        )
        cls.under_product = cls.env["product.product"].create(
            {
                "name": "Under-donation",
                "type": "consu",
                "list_price": 1.0,
                "uom_id": cls.env.ref("uom.product_uom_unit").id,
                "uom_po_id": cls.env.ref("uom.product_uom_unit").id,
            }
        )
        cls.over_product = cls.env["product.product"].create(
            {
                "name": "Over-donation",
                "type": "consu",
                "list_price": 1.0,
                "uom_id": cls.env.ref("uom.product_uom_unit").id,
                "uom_po_id": cls.env.ref("uom.product_uom_unit").id,
            }
        )
        cls.currency = cls.env["res.alt.currency"].create(
            {
                "name": "Food currency",
                "ident": "food",
                "engine": "foo",
                "currency_unit_product_id": cls.unit_product.id,
                "under_donation_product_id": cls.under_product.id,
                "over_donation_product_id": cls.over_product.id,
            }
        )
        cls.wallet = cls.env["res.partner.backend"].create(
            {
                "name": "food:1",
                "alt_currency_id": cls.currency.id,
                "partner_id": cls.partner.id,
                "ident": "1",
            }
        )
        cls.contract = cls.env["contract.contract"].create(
            {
                "name": "Allocation contract",
                "partner_id": cls.partner.id,
                "wallet_id": cls.wallet.id,
                "create_credit_requests": True,
                "line_recurrence": False,
                "date_start": fields.Date.today(),
            }
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _link(self, allocation, contribution):
        """Link the partner to its contract and set both amounts.

        :param allocation: allocation amount.
        :param contribution: contribution amount.
        :return: None
        """
        self.partner.write(
            {
                "allocation_contract_id": self.contract.id,
                "allocation_amount": allocation,
                "contribution_amount": contribution,
            }
        )

    def _active_lines(self, contract=None):
        """Return the active, non-structural lines of a contract.

        :param contract: contract to inspect, defaults to the test contract.
        :return: a ``contract.line`` recordset.
        """
        contract = contract or self.contract
        return contract.contract_line_ids.filtered(
            lambda line: not line.is_canceled and not line.display_type
        )

    def _single_line(self, product, contract=None):
        """Return the only active line carrying a product.

        :param product: the expected product.
        :param contract: contract to inspect, defaults to the test contract.
        :return: a ``contract.line`` record.
        """
        lines = self._active_lines(contract).filtered(
            lambda line: line.product_id == product
        )
        self.assertEqual(
            len(lines), 1, "Expected exactly one active line for %s" % product.name
        )
        return lines

    def _donation_lines(self, contract=None):
        """Return the active donation lines of a contract.

        :param contract: contract to inspect, defaults to the test contract.
        :return: a ``contract.line`` recordset.
        """
        products = self.under_product | self.over_product
        return self._active_lines(contract).filtered(
            lambda line: line.product_id in products
        )

    def _create_partner_contract(self, currency=None, wallet=True):
        """Create a partner with its own contract for a given currency.

        :param currency: currency to use, defaults to the test currency.
        :param wallet: whether to create a wallet for the contract.
        :return: a ``contract.contract`` record.
        """
        currency = currency or self.currency
        partner = self.env["res.partner"].create({"name": "Other member"})
        values = {
            "name": "Other allocation contract",
            "partner_id": partner.id,
            "create_credit_requests": True,
            "line_recurrence": False,
            "date_start": fields.Date.today(),
        }
        if wallet:
            backend = self.env["res.partner.backend"].create(
                {
                    "name": "%s:2" % currency.ident,
                    "alt_currency_id": currency.id,
                    "partner_id": partner.id,
                    "ident": "2",
                }
            )
            values["wallet_id"] = backend.id
        return partner, self.env["contract.contract"].create(values)

    # ------------------------------------------------------------------
    # Synchronisation cases
    # ------------------------------------------------------------------
    def test_equal_amounts_create_one_currency_line(self):
        """Equal amounts produce a single line for the currency unit."""
        self._link(100.0, 100.0)

        line = self._single_line(self.unit_product)
        self.assertAlmostEqual(line.quantity, 100.0)
        self.assertAlmostEqual(line.price_unit, 1.0)
        self.assertAlmostEqual(line.price_subtotal, 100.0)
        self.assertFalse(self._donation_lines())
        self.assertTrue(self.contract.different_credit_request_amount)
        self.assertAlmostEqual(self.contract.credit_request_amount, 100.0)

    def test_allocation_higher_creates_under_donation_line(self):
        """Allocation above contribution produces a negative adjustment."""
        self._link(100.0, 80.0)

        unit_line = self._single_line(self.unit_product)
        self.assertAlmostEqual(unit_line.quantity, 100.0)
        self.assertAlmostEqual(unit_line.price_unit, 1.0)

        donation_line = self._single_line(self.under_product)
        self.assertAlmostEqual(donation_line.quantity, 1.0)
        self.assertAlmostEqual(donation_line.price_unit, -20.0)
        self.assertAlmostEqual(donation_line.price_subtotal, -20.0)

        self.assertAlmostEqual(
            sum(self._active_lines().mapped("price_subtotal")), 80.0
        )
        self.assertAlmostEqual(self.contract.credit_request_amount, 100.0)

    def test_contribution_higher_creates_over_donation_line(self):
        """Contribution above allocation produces a positive adjustment."""
        self._link(100.0, 120.0)

        unit_line = self._single_line(self.unit_product)
        self.assertAlmostEqual(unit_line.quantity, 100.0)

        donation_line = self._single_line(self.over_product)
        self.assertAlmostEqual(donation_line.quantity, 1.0)
        self.assertAlmostEqual(donation_line.price_unit, 20.0)
        self.assertAlmostEqual(donation_line.price_subtotal, 20.0)

        self.assertAlmostEqual(
            sum(self._active_lines().mapped("price_subtotal")), 120.0
        )
        self.assertAlmostEqual(self.contract.credit_request_amount, 100.0)

    def test_adjustment_line_switches_from_under_to_over(self):
        """The donation line moves from under to over without duplication."""
        self._link(100.0, 80.0)
        self._link(100.0, 120.0)

        donation_lines = self._donation_lines()
        self.assertEqual(len(donation_lines), 1)
        self.assertEqual(donation_lines.product_id, self.over_product)
        self.assertAlmostEqual(donation_lines.price_unit, 20.0)

    def test_zero_difference_removes_adjustment_line(self):
        """Returning to equal amounts removes the donation line."""
        self._link(100.0, 80.0)
        donation_line = self._donation_lines()
        self.assertEqual(len(donation_line), 1)

        self._link(100.0, 100.0)

        self.assertFalse(self._donation_lines())
        self.assertEqual(len(self._active_lines()), 1)
        self.assertAlmostEqual(self._single_line(self.unit_product).quantity, 100.0)

    def test_zero_amounts_remove_all_managed_lines(self):
        """Zero amounts remove both the unit and donation lines."""
        self._link(100.0, 80.0)
        self.assertEqual(len(self._active_lines()), 2)

        self._link(0.0, 0.0)

        self.assertFalse(self._active_lines())

    def test_allocation_change_updates_unit_quantity(self):
        """A new allocation updates the quantity without touching the price."""
        self._link(100.0, 100.0)
        self._link(60.0, 60.0)

        line = self._single_line(self.unit_product)
        self.assertAlmostEqual(line.quantity, 60.0)
        self.assertAlmostEqual(line.price_unit, 1.0)

    def test_credit_request_amount_follows_allocation(self):
        """The contract credit request amount is forced to the allocation."""
        self._link(100.0, 80.0)
        self.assertTrue(self.contract.different_credit_request_amount)
        self.assertAlmostEqual(self.contract.credit_request_amount, 100.0)

        self._link(120.0, 120.0)
        self.assertTrue(self.contract.different_credit_request_amount)
        self.assertAlmostEqual(self.contract.credit_request_amount, 120.0)

    def test_unrelated_partner_write_keeps_lines_untouched(self):
        """Unrelated partner writes do not recreate or duplicate lines."""
        self._link(100.0, 80.0)
        unit_line = self._single_line(self.unit_product)
        donation_line = self._single_line(self.under_product)

        self.partner.write({"name": "Renamed member"})

        self.assertEqual(self._single_line(self.unit_product), unit_line)
        self.assertEqual(self._single_line(self.under_product), donation_line)
        self.assertEqual(len(self._active_lines()), 2)

    def test_partner_without_contract_is_ignored(self):
        """A partner without an allocation contract is left untouched."""
        partner = self.env["res.partner"].create(
            {"name": "No contract", "allocation_amount": 100.0}
        )
        self.assertFalse(partner.allocation_contract_id)

    def test_recurring_invoice_and_credit_request(self):
        """The next invoice follows the contribution, the credit the allocation."""
        income_account = self.env["account.account"].create(
            {
                "code": "700000",
                "name": "Allocation income",
                "account_type": "income",
                "company_id": self.env.company.id,
            }
        )
        receivable_account = self.env["account.account"].create(
            {
                "code": "411000",
                "name": "Allocation receivable",
                "account_type": "asset_receivable",
                "reconcile": True,
                "company_id": self.env.company.id,
            }
        )
        self.partner.property_account_receivable_id = receivable_account
        journal = self.env["account.journal"].create(
            {
                "name": "Allocation sales",
                "type": "sale",
                "code": "ALLO",
                "company_id": self.env.company.id,
            }
        )
        for product in self.unit_product | self.under_product | self.over_product:
            product.property_account_income_id = income_account
        self.contract.write(
            {
                "journal_id": journal.id,
                "recurring_next_date": fields.Date.today(),
            }
        )

        self._link(100.0, 80.0)
        invoices = self.contract._recurring_create_invoice()

        self.assertEqual(len(invoices), 1)
        invoice = invoices
        self.assertAlmostEqual(invoice.amount_total, 80.0)
        self.assertAlmostEqual(
            sum(invoice.invoice_line_ids.mapped("price_subtotal")), 80.0
        )
        self.assertEqual(len(invoice.credit_request_ids), 1)
        self.assertAlmostEqual(invoice.credit_request_ids.amount, 100.0)

    # ------------------------------------------------------------------
    # Configuration failures
    # ------------------------------------------------------------------
    def test_contribution_without_allocation_raises(self):
        """A contribution without allocation is rejected during alignment."""
        with self.assertRaises(UserError):
            self._link(0.0, 50.0)

    def test_missing_currency_unit_product_raises(self):
        """A currency without unit product blocks the alignment."""
        currency = self.env["res.alt.currency"].create(
            {
                "name": "No unit currency",
                "ident": "no-unit",
                "engine": "foo",
                "under_donation_product_id": self.under_product.id,
                "over_donation_product_id": self.over_product.id,
            }
        )
        partner, contract = self._create_partner_contract(currency=currency)
        with self.assertRaises(UserError):
            partner.write(
                {
                    "allocation_contract_id": contract.id,
                    "allocation_amount": 10.0,
                    "contribution_amount": 10.0,
                }
            )

    def test_missing_donation_product_raises(self):
        """A required but missing donation product blocks the alignment."""
        self.currency.under_donation_product_id = False
        with self.assertRaises(UserError):
            self._link(100.0, 80.0)

    def test_contract_without_wallet_raises(self):
        """A contract without wallet cannot resolve the currency products."""
        partner, contract = self._create_partner_contract(wallet=False)
        with self.assertRaises(UserError):
            partner.write(
                {
                    "allocation_contract_id": contract.id,
                    "allocation_amount": 10.0,
                    "contribution_amount": 10.0,
                }
            )

    def test_contract_of_another_partner_is_rejected(self):
        """A contract belonging to another partner cannot be linked."""
        other_partner, other_contract = self._create_partner_contract()
        with self.assertRaises(ValidationError):
            self.partner.write({"allocation_contract_id": other_contract.id})

    def test_archived_contract_is_rejected(self):
        """An archived contract cannot be linked to a partner."""
        other_partner, other_contract = self._create_partner_contract()
        other_contract.write({"active": False})
        with self.assertRaises(ValidationError):
            self.partner.write({"allocation_contract_id": other_contract.id})

    def test_negative_amounts_are_rejected(self):
        """Negative allocation or contribution amounts are rejected."""
        with self.assertRaises(ValidationError):
            self.partner.write({"allocation_amount": -1.0})
            self.env.flush_all()
        with self.assertRaises(ValidationError):
            self.partner.write({"contribution_amount": -1.0})
            self.env.flush_all()

    # ------------------------------------------------------------------
    # Contract lifecycle
    # ------------------------------------------------------------------
    def test_contract_archiving_clears_partner_link(self):
        """Archiving the contract clears the partner back-reference."""
        self._link(100.0, 80.0)
        self.assertEqual(self.partner.allocation_contract_id, self.contract)

        self.contract.write({"active": False})

        self.assertFalse(self.partner.allocation_contract_id)

    # ------------------------------------------------------------------
    # Partner form view
    # ------------------------------------------------------------------
    def test_partner_form_places_fields_in_wallet_page(self):
        """The allocation fields live in the wallet page, not a new page."""
        arch = self.env["res.partner"].get_view(
            view_id=self.env.ref("base.view_partner_form").id,
            view_type="form",
        )["arch"]
        tree = etree.fromstring(arch.encode())

        wallet_pages = tree.xpath("//page[@name='lcc_backend']")
        self.assertEqual(len(wallet_pages), 1)
        for field_name in (
            "allocation_contract_id",
            "allocation_amount",
            "contribution_amount",
        ):
            self.assertTrue(
                wallet_pages[0].xpath(".//field[@name='%s']" % field_name),
                "%s missing from the wallet page" % field_name,
            )

        self.assertFalse(tree.xpath("//page[@name='allocation_contract']"))
        self.assertFalse(tree.xpath("//field[@name='contract_id']"))
