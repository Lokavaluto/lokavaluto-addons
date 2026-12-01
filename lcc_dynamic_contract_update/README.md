# lcc_dynamic_contract_update

Keep existing partner-linked contracts and their recurring line synchronised with
selected partner data.

This module provides a generic mechanism only. It does not define any business
mapping by itself: a consumer module declares which partner fields are copied to
the contract, which fields drive the recurring product selection, and which
values the recurring line must carry.

## Features

- One dynamic contract per partner (`res.partner.contract_id`).
- Synchronisation of selected partner fields to an existing contract.
- Product A/B selection from two configurable numeric partner fields.
- Creation or update of the recurring contract line when the selected product or
  the configured trigger fields change.
- Deferred update while a related invoice is in progress, applied when the
  invoice is paid.
- Clearing of the partner link when the contract is archived.
- Per-company configuration of the two products and the two comparison fields.
- Extension hooks so consumer modules can contribute their own mapping.

## Scope

The module updates existing contracts that are linked to a partner. Contracts
are created manually; the module does not create them.

It never modifies invoices or credit requests that have already been issued.

When a related invoice is still in progress, the contract update is deferred. The
module records the pending update and applies it only once that invoice is paid,
so the contract never diverges from an invoice that is being settled.

## Installation

Install `lcc_dynamic_contract_update`. It depends on
`lcc_credit_requests_from_contracts` and OCA `contract`.

## Configuration

Configure the following per company in Settings:

- Dynamic Contract Product A
- Dynamic Contract Product B
- Comparison Field 1
- Comparison Field 2

Product A is used when `(Comparison Field 1 - Comparison Field 2)` is negative;
Product B is used otherwise.

A consumer module extends the mapping hooks to define:

- which partner fields are copied to the contract;
- which partner fields trigger a line resynchronisation;
- the values written to the recurring line (quantity, price, product).

## Usage

Create the contract manually, link it to the partner through the dynamic contract
field, and configure the two products and comparison fields. The module then keeps
the contract and its recurring line aligned with the consumer module's mapping
rules, deferring updates while a related invoice is unpaid.

## Credits

- Contributors: Lokavaluto / Elabore
- Maintainer: Lokavaluto
