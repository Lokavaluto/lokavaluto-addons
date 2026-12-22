import json
from unittest.mock import MagicMock

import requests

REQUEST_PATH = "odoo.addons.lcc_cyclos_base.models.res_alt_currency.requests.request"
## Cyclos group of the users of the fake Cyclos, as Cyclos returns it.
MEMBERS = {"id": "100", "internalName": "members", "name": "Members"}
PROFESSIONAL = {"id": "200", "internalName": "professional", "name": "Professionals"}
## Address configuration of the fake Cyclos: the fields of the Moneko
## Cyclos, an address being optional unless a test requires one.
ADDRESS_CONFIGURATION = {
    "enabledFields": ["addressLine1", "addressLine2", "zip", "city"],
    "requiredFields": ["addressLine1", "zip", "city"],
    "availability": "optional",
}
## Answer of Cyclos to ``POST /users``.
REGISTRATION = {
    "user": {"id": "1234"},
    "status": "active",
    "principals": [{"type": {"internalName": "username"}, "value": "868256"}],
}


class FakeCyclosUsers:
    """Stand-in for ``requests.request`` answering the Cyclos user calls.

    ``edit_data`` maps a Cyclos user id to the ``user`` object that
    ``GET /users/{id}/data-for-edit`` returns; ``refuse`` lists the user
    ids whose update Cyclos refuses; ``editable`` lists the fields Cyclos
    lets Odoo set, when creating or editing a user; ``groups`` maps a
    Cyclos user id to its group, as ``GET /{user}/group`` returns it
    (``MEMBERS`` for the others); ``registration_groups`` is the answer of
    ``GET /users/groups-for-registration``; ``addresses`` maps a Cyclos
    user id to its addresses as ``GET /{user}/addresses/list-data`` lists
    them, and ``address_edit`` an address id to the ``address`` object of
    ``GET /addresses/{id}/data-for-edit``; ``address_configuration`` is
    the address configuration of Cyclos; ``requirements`` gives what
    Cyclos requires of users (``emailRequired``, ``generatedUsername``,
    ``customFields``) in ``data-for-new`` and ``data-for-edit``;
    ``registration`` is the answer to ``POST /users``; ``unreachable``
    makes every call fail as when Cyclos cannot be reached. ``ignore`` lists
    mapped field names whose writes Cyclos accepts without saving them.
    """

    def __init__(
        self,
        edit_data=None,
        refuse=(),
        editable=("name", "username", "email", "city", "other", "address"),
        groups=None,
        registration_groups=(),
        addresses=None,
        address_edit=None,
        address_configuration=None,
        requirements=None,
        registration=None,
        unreachable=False,
        ignore=(),
    ):
        self.edit_data = edit_data or {}
        self.refuse = set(refuse)
        self.ignore = set(ignore)
        self.groups = groups or {}
        self.registration_groups = list(registration_groups)
        self.addresses = addresses or {}
        self.address_edit = address_edit or {}
        self.address_configuration = address_configuration or ADDRESS_CONFIGURATION
        self.requirements = {
            "emailRequired": False,
            "generatedUsername": True,
            "customFields": [],
            **(requirements or {}),
        }
        self.registration = REGISTRATION if registration is None else registration
        self.unreachable = unreachable
        self.field_actions = {name: {"edit": True} for name in editable}
        self.calls = []

    def sent(self, method, path):
        return [
            json.loads(kw["data"])
            for m, url, kw in self.calls
            if m.lower() == method and url.endswith(path)
        ]

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.unreachable:
            raise requests.exceptions.ConnectionError("Cyclos is unreachable")
        if url.endswith("/users/groups-for-registration"):
            return MagicMock(text=json.dumps(self.registration_groups))
        if url.endswith("/group"):
            user_id = url.rsplit("/", 2)[1]
            group = self.groups.get(user_id, MEMBERS)
            return MagicMock(text=json.dumps({"group": group, "status": "active"}))
        if "/addresses" in url:
            return self._address_call(method.lower(), url, kwargs.get("data"))
        if url.endswith("/data-for-edit"):
            user_id = url.split("/users/")[1].split("/")[0]
            return MagicMock(
                text=json.dumps(
                    {
                        "user": self.edit_data[user_id],
                        "profileFieldActions": self.field_actions,
                        "emailRequired": self.requirements["emailRequired"],
                        "customFields": self.requirements["customFields"],
                    }
                )
            )
        if "/users/data-for-new" in url:
            return MagicMock(
                text=json.dumps(
                    {
                        "profileFieldActions": self.field_actions,
                        "addressConfiguration": {**self.address_configuration, "edit": True},
                        **self.requirements,
                    }
                )
            )
        if method.lower() == "put":
            user_id = url.rsplit("/", 1)[1]
            if user_id in self.refuse:
                return cyclos_answer(url, 422, {"code": "validation", "generalErrors": ["refused"]})
            user = json.loads(kwargs["data"])
            previous = self.edit_data[user_id]
            user["customValues"] = self._accepted(previous.get("customValues") or {}, user["customValues"])
            self.edit_data[user_id] = self._accepted(previous, user)
            return MagicMock(text="")
        if method.lower() == "post" and url.endswith("/users"):
            return MagicMock(text=json.dumps(self.registration))
        return MagicMock(text="{}")

    def _accepted(self, previous, sent, prefix=""):
        """Cyclos trims stored text, not the request captured in calls."""
        return {**previous, **{
            key: value.strip() if isinstance(value, str) else value
            for key, value in sent.items() if prefix + key not in self.ignore
        }}

    def _address_call(self, method, url, body):
        """Answer the calls on the addresses of Cyclos users."""
        parts = url.split("/api/", 1)[1].split("/")
        if parts[0] == "addresses":
            address_id = parts[1]
            if parts[-1] == "data-for-edit":
                data = {
                    "address": self.address_edit[address_id],
                    "canEdit": True,
                    **self.address_configuration,
                }
                return MagicMock(text=json.dumps(data))
            if address_id in self.refuse:
                return cyclos_answer(
                    url, 422, {"code": "validation", "generalErrors": ["address refused"]}
                )
            self.address_edit[address_id] = self._accepted(
                self.address_edit[address_id], json.loads(body), "address."
            )
            return MagicMock(text="")
        user_id = parts[0]
        if parts[-1] == "list-data":
            data = {"addresses": self.addresses.get(user_id, []), "canCreate": True}
            return MagicMock(text=json.dumps(data))
        if parts[-1] == "data-for-new":
            data = {"address": {"name": "Address 1"}, **self.address_configuration}
            return MagicMock(text=json.dumps(data))
        address_id = "999"
        while address_id in self.address_edit:
            address_id = str(int(address_id) + 1)
        self.address_edit[address_id] = self._accepted({}, json.loads(body), "address.")
        self.addresses.setdefault(user_id, []).append({"id": address_id, "defaultAddress": True})
        return MagicMock(text=json.dumps(address_id))


def cyclos_answer(url, status, body):
    """Return a real HTTP answer of Cyclos, with ``status`` and the JSON
    ``body``: Odoo handles it as it handles the answers of Cyclos."""
    response = requests.Response()
    response.status_code = status
    response.url = url
    response._content = json.dumps(body).encode()
    return response


def add_group_rule(currency, reference="members", name="Everyone", **values):
    """Add to ``currency`` a rule giving the Cyclos group ``reference``."""
    group = currency._cyclos_group_for_reference(reference)
    return currency.env["cyclos.group.rule"].create(
        {
            "alt_currency_id": currency.id,
            "name": name,
            "cyclos_group_id": group.id,
            **values,
        }
    )
