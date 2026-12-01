from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Record the Cyclos user fields of existing wallets as sent, so that
    the update itself sends nothing: Odoo sends them once they change."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    env.flush_all()
    cr.execute(
        "UPDATE res_partner_backend SET cyclos_user_values_sent = cyclos_user_values "
        "WHERE cyclos_user_values IS NOT NULL RETURNING id"
    )
    wallets = env["res.partner.backend"].browse([row[0] for row in cr.fetchall()])
    wallets.invalidate_recordset(["cyclos_user_values_sent"])
    wallets.modified(["cyclos_user_values_sent"])
    env.flush_all()
