import ast
import datetime
import json
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

## Fields of the Cyclos user itself; keys starting with ``ADDRESS_PREFIX``
## are fields of its default address; all other keys are custom fields.
CYCLOS_BASIC_USER_FIELDS = ("name", "username", "email")
ADDRESS_PREFIX = "address."
## Fields of a Cyclos address that a line can give, as ``address.<field>``.
## Cyclos only keeps those of its address configuration (``enabledFields``)
## among ``ADDRESS_CONFIGURABLE_FIELDS``.
ADDRESS_CONFIGURABLE_FIELDS = (
    "addressLine1",
    "addressLine2",
    "street",
    "buildingNumber",
    "complement",
    "zip",
    "poBox",
    "neighborhood",
    "city",
    "region",
    "country",
)
ADDRESS_LOCATION_FIELDS = ("location.latitude", "location.longitude")
ADDRESS_FIELDS = ("name", *ADDRESS_CONFIGURABLE_FIELDS, *ADDRESS_LOCATION_FIELDS)
## Address that Odoo creates for a Cyclos user: the member chooses whether
## other members see it.
NEW_CYCLOS_ADDRESS = {"defaultAddress": True, "hidden": True}
## Basic profile fields of Cyclos users that a line cannot give: phones and
## images have their own resources, Cyclos generates account numbers, and
## the address is given field by field.
UNMAPPABLE_BASIC_FIELDS = ("phone", "image", "accountNumber", "address")
## Lines that a new Cyclos currency gets, and that updating the module adds
## to the existing ones: the fields of the user and of its address that
## Odoo sent before the lines existed. The position is sent only when the
## contact has one (Odoo stores none as 0, 0).
DEFAULT_CYCLOS_USER_FIELDS = (
    ("name", "partner_id.name"),
    ("email", "partner_id.email"),
    ("address.name", "partner_id.name"),
    ("address.addressLine1", "partner_id.street"),
    ("address.addressLine2", "partner_id.street2"),
    ("address.zip", "partner_id.zip"),
    ("address.city", "partner_id.city"),
    (
        "address.location.latitude",
        "=partner_id.partner_latitude "
        "if partner_id.partner_latitude or partner_id.partner_longitude else None",
    ),
    (
        "address.location.longitude",
        "=partner_id.partner_longitude "
        "if partner_id.partner_latitude or partner_id.partner_longitude else None",
    ),
)
## Prefix that makes a mapping value a Python expression in all cases.
EXPRESSION_PREFIX = "="
## Name of the wallet in mapping expressions.
ROOT_NAME = "record"


class RecordTracer:
    """Read-only view of records that records each field read.

    Every field read is added to ``paths`` as a dotted path from the
    wallet. Relational fields give tracers again; anything that is not a
    field (methods, private attributes) is refused, so that the recorded
    paths are all a value depends on.
    """

    def __init__(self, records, path, paths):
        object.__setattr__(self, "_records", records)
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_paths", paths)

    def __getattribute__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        records = object.__getattribute__(self, "_records")
        if name not in records._fields:
            raise ValueError(
                "only fields can be read in a mapping value: %r is not a "
                "field of %s" % (name, records._name)
            )
        path = object.__getattribute__(self, "_path")
        path = f"{path}.{name}" if path else name
        paths = object.__getattribute__(self, "_paths")
        paths.add(path)
        field = records._fields[name]
        value = records[name]
        if field.relational:
            return RecordTracer(value, path, paths)
        if value is False and field.type != "boolean":
            return None
        return value

    def __setattr__(self, name, value):
        raise AttributeError(name)

    def __iter__(self):
        records = object.__getattribute__(self, "_records")
        path = object.__getattribute__(self, "_path")
        paths = object.__getattribute__(self, "_paths")
        return iter([RecordTracer(record, path, paths) for record in records])

    def __len__(self):
        return len(object.__getattribute__(self, "_records"))

    def __bool__(self):
        return bool(object.__getattribute__(self, "_records"))

    def __repr__(self):
        return repr(object.__getattribute__(self, "_records"))


def evaluate_mapping_value(value, wallet, paths):
    """Return the value that ``value`` gives for ``wallet``.

    The rules are those of the key connector's ``MappingProxy``, with the
    wallet as record: a value naming a field of the wallet gives that
    field; otherwise, and always when it starts with ``=``, it is a Python
    expression where the fields of the wallet are names and ``record`` is
    the wallet. The fields read are added to ``paths``.
    """
    root = RecordTracer(wallet, "", paths)
    if value.startswith(EXPRESSION_PREFIX):
        expression = value[len(EXPRESSION_PREFIX) :]
    elif value in wallet._fields:
        return getattr(root, value)
    else:
        expression = value
    names = {
        node.id
        for node in ast.walk(ast.parse(expression, mode="eval"))
        if isinstance(node, ast.Name)
    }
    context = {name: getattr(root, name) for name in names if name in wallet._fields}
    if ROOT_NAME in names:
        context[ROOT_NAME] = root
    return safe_eval(expression, context)


def to_cyclos_text(value):
    """Return ``value`` as the text Cyclos expects for a user field."""
    if isinstance(value, RecordTracer):
        raise ValueError("the value is a record, not a field of it")
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ValueError("Cyclos cannot receive a value of type %s" % type(value).__name__)


def split_cyclos_values(values):
    """Return the Cyclos user fields ``values`` split in the fields of the
    user, and the fields of its default address (without prefix)."""
    user = {k: v for k, v in values.items() if not k.startswith(ADDRESS_PREFIX)}
    address = {
        k[len(ADDRESS_PREFIX) :]: v
        for k, v in values.items()
        if k.startswith(ADDRESS_PREFIX)
    }
    return user, address


def has_address(address_values):
    """Return whether the address fields ``address_values`` describe an
    address: a label or a position alone do not."""
    return any(address_values.get(name) for name in ADDRESS_CONFIGURABLE_FIELDS)


def dump_cyclos_values(values):
    """Return the computed Cyclos user fields ``values`` as stored on the
    wallet: equal values always give the same text."""
    return json.dumps(values, sort_keys=True)


def leaf_paths(paths):
    """Return ``paths`` without those leading to a longer one, which implies
    them."""
    return {
        path
        for path in paths
        if not any(other.startswith(path + ".") for other in paths)
    }


def watched_path(registry, model_name, path, check_leaf=True):
    """Return the dependency through which Odoo watches ``path``, read from
    a record of ``model_name``, or raise ``ValueError`` saying why Odoo
    cannot watch it.

    Odoo finds the records to recompute by searching on each field leading
    to the last one, so those must be searchable; the last one must change
    in Odoo's eyes, which a field computed without dependencies never does
    (``check_leaf``: its dependencies are only known once the registry is
    set up). The ``id`` of a record never changes: its relation does.
    """
    names = []
    previous = None
    for name in path.split("."):
        if name == "id":
            break
        field = registry[model_name]._fields.get(name)
        if field is None:
            raise ValueError("%r is not a field of %s" % (name, model_name))
        if previous is not None and not previous._description_searchable:
            raise ValueError(
                "%s cannot be searched, so Odoo cannot tell which wallets "
                "read %s" % (previous, field)
            )
        names.append(name)
        previous = field
        model_name = field.comodel_name
    if previous is None:
        return None
    if (
        check_leaf
        and previous.compute
        and not previous.store
        and not registry.field_depends.get(previous)
    ):
        raise ValueError("%s is computed without dependencies" % previous)
    return ".".join(names)


class CyclosUserMapping(models.Model):
    """A named table of Cyclos user fields for one currency."""

    _name = "cyclos.user.mapping"
    _description = "Cyclos user mapping"
    _order = "name, id"

    name = fields.Char(required=True, help="Name used to recognize this mapping when choosing it on a plan or currency.")
    currency_id = fields.Many2one(
        "res.alt.currency", string="Currency", required=True, ondelete="cascade",
        domain=[("engine", "=", "cyclos")],
        help="Currency whose wallets and Cyclos groups this mapping is for.",
    )
    line_ids = fields.One2many(
        "res.alt.currency.cyclos.user.field", "mapping_id", string="Cyclos user fields",
        copy=True, help="Ordered rules that say which Odoo value to use for each Cyclos field and group.",
    )

    @api.constrains("currency_id")
    def _check_currency(self):
        for mapping in self:
            if mapping.currency_id.engine != "cyclos":
                raise ValidationError(_("A Cyclos mapping must belong to a Cyclos currency."))
        if any(
            currency.cyclos_user_mapping_id.currency_id != currency
            for currency in self._electing_currencies()
        ):
            raise ValidationError(_("The elected Cyclos mapping must belong to the same currency."))
        self.line_ids._check_one_line_per_group()

    def copy(self, default=None):
        self.ensure_one()
        default = dict(default or {})
        default.setdefault("name", _("%s (copy)") % self.name)
        return super().copy(default)

    def _electing_currencies(self):
        """Currencies that actually use one of these mappings, including archived ones."""
        if not self:
            return self.env["res.alt.currency"]
        return self.env["res.alt.currency"].with_context(active_test=False).search(
            [("cyclos_user_mapping_id", "in", self.ids)]
        )

    def _running_currencies(self):
        return self.env["cyclos.user.sync"].sudo().search([
            ("mapping_id", "in", self.ids), ("automatic", "=", True),
        ]).currency_id

    def _cyclos_user_lines(self, group):
        lines = {}
        for line in self.line_ids.sorted(lambda line: (line.sequence, line.id)):
            if line.group_ids and group not in line.group_ids:
                continue
            if line.name in lines and not line.group_ids:
                continue
            lines[line.name] = line
        return self.env["res.alt.currency.cyclos.user.field"].concat(*lines.values())

    def _cyclos_user_values(self, wallet, paths):
        return {line.name: line._cyclos_text(wallet, paths)
                for line in self._cyclos_user_lines(wallet.cyclos_group_id)}

    def unlink(self):
        ## Clear the election through the ORM so wallet dependencies are notified.
        self.check_access_rights("unlink")
        self.check_access_rule("unlink")
        self._electing_currencies().write({"cyclos_user_mapping_id": False})
        return super().unlink()


class CyclosUserField(models.Model):
    """A field of the Cyclos users of a currency, and how Odoo computes it."""

    _name = "res.alt.currency.cyclos.user.field"
    _description = "Cyclos user field computed by Odoo"
    _order = "mapping_id, sequence, id"

    mapping_id = fields.Many2one(
        "cyclos.user.mapping", string="Cyclos mapping", required=True,
        ondelete="cascade", index=True,
    )
    currency_id = fields.Many2one(related="mapping_id.currency_id", store=True, string="Currency")
    sequence = fields.Integer(default=10, help="Order of this rule in the mapping. Drag the handle to move it.")
    name = fields.Char(
        string="Cyclos field",
        required=True,
        help="Internal name of the field of the Cyclos user: ``name``, "
        "``username``, ``email``, a custom field, or ``address.<field>`` for "
        "a field of its default address (``address.city``, "
        "``address.location.latitude``...).",
    )
    value = fields.Char(
        string="Value",
        required=True,
        help="Name of a field of the wallet, or a Python expression where "
        "the fields of the wallet are names and ``record`` is the wallet. "
        "A value starting with ``=`` is always a Python expression.",
    )
    group_ids = fields.Many2many(
        "cyclos.group",
        string="Cyclos groups",
        domain="[('alt_currency_id', '=', currency_id)]",
        help="Groups whose users get this line; empty for all groups. For a "
        "user of a group, a line naming the group replaces the line of the "
        "same Cyclos field for all groups.",
    )

    def cyclos_importability(self):
        """Return whether the mapping is reversible and a reason if it is not."""
        self.ensure_one()
        self.check_access_rights("read")
        self.check_access_rule("read")
        target, reason = self._cyclos_import_target()
        return bool(target), reason

    def _cyclos_import_target(self):
        """Return (record role, field name) for a writable local scalar path."""
        self.ensure_one()
        path = self.value.strip().removeprefix("=").strip().split(".")
        if len(path) == 1 and path[0].isidentifier():
            role, model, name = "wallet", "res.partner.backend", path[0]
        elif len(path) == 2 and path[0] == "partner_id" and path[1].isidentifier():
            role, model, name = "contact", "res.partner", path[1]
        else:
            return None, _("Only plain fields of this wallet or contact can be imported.")
        field = self.env[model]._fields.get(name)
        if not self._cyclos_import_safe_field(role, name, field):
            return None, _("The destination is not a writable stored scalar field.")
        return (role, name), False

    @staticmethod
    def _cyclos_import_safe_field(role, name, field):
        """Exclude fields with writes beyond their stored scalar value."""
        if role == "wallet" and name != "cyclos_login":
            return False  ## Other wallet fields control identity or bookkeeping.
        if role == "contact" and (
            name in ("active", "is_company", "type")  ## Archive, company and address hierarchy.
            or name.startswith("signup_")  ## Account invitations and tokens.
        ):
            return False
        return bool(field and not (
            not field.store or field.related or field.automatic or field.company_dependent
            or field.compute or field.readonly or field.groups  ## Inverses and restricted data.
            or field.type not in (
                "char", "text", "integer", "float", "boolean", "date", "datetime",
                "selection",
            )
        ))

    def _cyclos_import_selection(self):
        """Choose the first eligible mapping per target, with reasons for omissions."""
        chosen, skipped, seen = [], [], set()
        for line in self.sorted(lambda line: (line.sequence, line.id)):
            target, reason = line._cyclos_import_target()
            if not target:
                skipped.append((line, "export_only", reason))
            elif target in seen:
                skipped.append((line, "duplicate", _("An earlier line targets the same field.")))
            else:
                seen.add(target)
                chosen.append((line, target))
        return chosen, skipped

    @api.constrains("name")
    def _check_cyclos_field(self):
        """Refuse Cyclos fields that Odoo cannot set through the lines."""
        for line in self:
            if line.name in UNMAPPABLE_BASIC_FIELDS:
                raise ValidationError(
                    _(
                        "Odoo cannot set the field %(field)s of Cyclos users: "
                        "phones, images and account numbers are not sent, and "
                        "the address is given field by field (%(address)s)."
                    )
                    % {
                        "field": line.name,
                        "address": ", ".join(ADDRESS_PREFIX + f for f in ADDRESS_FIELDS),
                    }
                )
            if (
                line.name.startswith(ADDRESS_PREFIX)
                and line.name[len(ADDRESS_PREFIX) :] not in ADDRESS_FIELDS
            ):
                raise ValidationError(
                    _(
                        "%(field)s is not a field of Cyclos addresses: use one "
                        "of %(address)s."
                    )
                    % {
                        "field": line.name,
                        "address": ", ".join(ADDRESS_PREFIX + f for f in ADDRESS_FIELDS),
                    }
                )

    @api.constrains("mapping_id", "name", "group_ids")
    def _check_one_line_per_group(self):
        """Refuse two lines giving the same Cyclos field to a group."""
        for line in self:
            if line.group_ids.alt_currency_id - line.mapping_id.currency_id:
                raise ValidationError(
                    _("The Cyclos field %s names a group of another currency.")
                    % line.name
                )
        for mapping in self.mapping_id:
            lines_by_name = defaultdict(list)
            for line in mapping.line_ids:
                lines_by_name[line.name].append(line)
            for name, lines in lines_by_name.items():
                if sum(1 for line in lines if not line.group_ids) > 1:
                    raise ValidationError(
                        _(
                            "The Cyclos field %(field)s in mapping %(mapping)s has "
                            "several lines for all groups."
                        )
                        % {"field": name, "mapping": mapping.display_name}
                    )
                seen = self.env["cyclos.group"]
                for line in lines:
                    twice = line.group_ids & seen
                    if twice:
                        raise ValidationError(
                            _(
                                "The Cyclos field %(field)s in mapping %(mapping)s has "
                                "several lines for the group %(group)s."
                            )
                            % {
                                "field": name,
                                "mapping": mapping.display_name,
                                "group": twice[0].display_name,
                            }
                        )
                    seen |= line.group_ids

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines.mapping_id._running_currencies()._cyclos_mapping_changed()
        return lines

    def write(self, vals):
        mappings = self.mapping_id
        res = super().write(vals)
        (mappings | self.mapping_id)._running_currencies()._cyclos_mapping_changed()
        return res

    def unlink(self):
        currencies = self.mapping_id._running_currencies()
        res = super().unlink()
        currencies._cyclos_mapping_changed()
        return res

    def _cyclos_text(self, wallet, paths):
        """Return the text of this Cyclos field for ``wallet``."""
        self.ensure_one()
        try:
            return to_cyclos_text(evaluate_mapping_value(self.value, wallet, paths))
        except Exception as e:
            raise UserError(
                _(
                    "Cannot compute the Cyclos field %(field)s of %(wallet)s "
                    "from %(value)r: %(error)s"
                )
                % {
                    "field": self.name,
                    "wallet": wallet.display_name,
                    "value": self.value,
                    "error": e,
                }
            ) from e
