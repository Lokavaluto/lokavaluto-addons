{
    "name": "lcc_cyclos_base",
    "summary": """
        Cyclos models and api for cyclos transaction backend
        """,
    "author": "Lokavaluto",
    "website": "https://lokavaluto.fr",
    "category": "Website",
    "version": "16.0.1.19.0",
    "licence": "AGPL-3",
    # any module necessary for this one to work correctly
    "depends": [
        "base",
        "mail",
        "lcc_lokavaluto_app_connection",
        "lcc_members",
        "auth_oauth",
    ],
    # always loaded
    "data": [
        "security/ir.model.access.csv",
        "security/cyclos_sync_rules.xml",
        "wizards/create_cyclos_wallet_wizard.xml",
        "views/cyclos_group_rule.xml",
        "views/cyclos_sync_plan.xml",
        "views/cyclos_user_mapping.xml",
        "views/res_alt_currency.xml",
        "views/res_partner_view.xml",
        "views/wallet.xml",
        "data/cyclos_data.xml",
        "data/mail_template_cyclos_password_setup.xml",
        "data/mail_template_cyclos_link.xml",
        "data/ir_cron_cyclos_password_setup.xml",
        "data/ir_cron_cyclos_user_fields.xml",
        "data/ir_cron_cyclos_sync_retention.xml",
    ],
    "assets": {
        "web.assets_frontend": [
            "lcc_cyclos_base/static/src/scss/signup.scss",
        ],
        "web.assets_backend": [
            "lcc_cyclos_base/static/src/js/cyclos_sync_autorefresh.js",
            "lcc_cyclos_base/static/src/xml/cyclos_sync_autorefresh.xml",
        ],
        "web.qunit_suite_tests": [
            "lcc_cyclos_base/static/tests/cyclos_sync_autorefresh_tests.js",
        ],
    },
    # only loaded in demonstration mode
    "demo": [],
}
