# lcc_dynamic_contract_update

Keep the recurring lines of a partner's allocation contract aligned with the
partner's allocation and contribution amounts.

## Features

- One allocation contract per partner, linked through
  `res.partner.allocation_contract_id`.
- Allocation and contribution amounts carried by the partner.
- Automatic alignment of the contract recurring lines whenever one of those
  amounts changes.
- The currency unit line carries the allocation amount as a quantity, with a
  unit price of one.
- When the contribution is lower than the allocation, an under-donation line
  carries the negative difference.
- When the contribution is higher than the allocation, an over-donation line
  carries the positive difference.
- When both amounts are equal, no adjustment line is used.
- The credit request amount follows the allocation amount, so the wallet is
  credited with the allocation while the invoice total follows the
  contribution.
- The partner link is cleared when the contract is archived.

## Scope

The module updates existing contracts that are linked to a partner. Contracts
are created manually; the module does not create them.

It never modifies invoices or credit requests that have already been issued.
An update always applies to the next generated invoice.

The module does not compute the allocation and contribution amounts. Consumer
modules either write them through `res.partner.write()`, which triggers the
alignment, or call `res.partner._sync_allocation_contract()` after writing
them.

## Installation

Install `lcc_dynamic_contract_update`. It depends on `account`, OCA `contract`,
`lcc_credit_requests_from_contracts` and `lcc_lokavaluto_app_connection`.

## Configuration

On the alternative currency, configure:

- Currency Unit Product: the digital currency unit to credit to the wallet.
- Under-donation Product: used when the allocation is higher than the
  contribution.
- Over-donation Product: used when the contribution is higher than the
  allocation.

The contract must have a wallet set, so the module can resolve its currency and
the products configured on it.

## Usage

Create the contract manually, set its wallet, link it to the partner through
the allocation contract field, and set the allocation and contribution amounts.
The recurring lines are aligned immediately.

With an allocation of 100 and a contribution of 80, the contract receives a
currency unit line of 100 units at one currency unit each and an under-donation
line of one unit at -20. The next invoice totals 80 while the wallet is
credited with 100.

## Credits

- Contributors: Lokavaluto / Elabore
- Maintainer: Lokavaluto
