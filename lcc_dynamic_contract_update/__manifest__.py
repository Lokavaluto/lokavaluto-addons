# Copyright 2026 Lokavaluto
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

{
    "name": "lcc_dynamic_contract_update",
    "version": "16.0.1.0.0",
    "author": "Lokavaluto",
    "website": "https://lokavaluto.fr",
    "license": "AGPL-3",
    "category": "Tools",
    "summary": "Keep allocation contract lines aligned with the allocation "
    "and contribution amounts of a partner",
    "depends": [
        "account",
        "contract",
        "lcc_credit_requests_from_contracts",
        "lcc_lokavaluto_app_connection",
    ],
    "external_dependencies": {
        "python": [],
    },
    "data": [
        "views/res_alt_currency.xml",
        "views/res_partner.xml",
    ],
    "demo": [],
    "installable": True,
    "auto_install": False,
    "application": False,
}
