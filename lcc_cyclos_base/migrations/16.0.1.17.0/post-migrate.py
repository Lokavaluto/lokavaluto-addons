from odoo import SUPERUSER_ID, api
from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Remove only the obsolete wallet To Dos, without posting completion messages."""
    if not column_exists(cr, "res_partner_backend", "cyclos_uncertain_activity_id"):
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    cr.execute("""
        SELECT activity.id
          FROM res_partner_backend wallet
          JOIN mail_activity activity ON activity.id = wallet.cyclos_uncertain_activity_id
         WHERE activity.res_model = 'res.partner.backend' AND activity.res_id = wallet.id
           AND activity.activity_type_id = %s
    """, (env.ref("mail.mail_activity_data_todo").id,))
    env["mail.activity"].browse([row[0] for row in cr.fetchall()]).unlink()
