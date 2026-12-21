from marshmallow import fields

from odoo.addons.datamodel.core import Datamodel


class WalletUpdate(Datamodel):
    _name = "wallet.update"

    data = fields.Dict(required=True)


class WalletLabel(Datamodel):
    _name = "wallet.label"

    label = fields.String(required=True, allow_none=True)
