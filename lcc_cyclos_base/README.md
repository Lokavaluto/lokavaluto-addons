# lcc_cyclos_base


Base models and logics using cyclos as transaction provider for numeric local complementary currency
It's part of Lokavaluto Project (https://lokavaluto.fr)

## Installation


Just install lcc_cyclos_base, all dependencies
will be installed by default.

## Configuration 

### Link with Cyclos instance

Define the Cyclos instance to which Odoo must connect in ``Settings/Digital Currency``

Odoo authenticates on the Cyclos REST API with the configured login and
password. Cyclos looks the login up with the default user identification
method of its ``webServices`` channel (``GET /api/auth/data-for-login``
shows it as ``defaultPrincipalType``). If the configured login is of
another kind, set ``Login type for cyclos server`` to the internal name of
that identification method (for instance ``username``): Odoo then sends it
in the ``Principal-Type`` header of every request.

A wrong login type makes Cyclos answer ``401`` with code ``login``, and
Cyclos blocks the IP address of the Odoo server for a while after a few
such failures (code ``remoteAddressBlocked``).

The internal names of the Cyclos objects Odoo uses depend on how the
Cyclos instance was configured. Set them on the currency (the defaults
match the Lokavaluto Cyclos configuration):

- ``Cyclos payment type to credit a user wallet`` / ``... a company
  wallet``: payment types used to credit wallets, as
  ``<system account type>.<transfer type>`` (defaults ``debit.toUser``
  and ``debit.toPro``; ``GET /api/system/payments/data-for-perform``
  lists the available ones).
- ``Cyclos reconversion account type``: system account type receiving
  the reconversion payments (default ``debit``; ``GET
  /api/system/accounts`` lists the system account types).
- ``Cyclos password type of wallets``: password type that Odoo gives a
  temporary value when it creates a wallet user, and that it sets when
  it forces the password of a wallet user (default
  ``-4307382460900696903``; the internal name, e.g. ``login``, also
  works).

### Cyclos groups

The ``Cyclos groups`` of the currency list the groups of the Cyclos
users. The ``Load groups from Cyclos`` button adds the groups in which
Cyclos lets Odoo register users (``GET
/api/users/groups-for-registration``) and brings their labels up to
date. Cyclos designates a group by its internal name, or by its id when
it has none.

Odoo records the group of the user of each wallet (``Cyclos group`` of
the wallet): the group it creates the user in, then the group it reads
from Cyclos (``GET /api/{user}/group``) each time before sending the
fields of the user, since a Cyclos administrator may have moved the
user. A group that Odoo did not know yet is added to the list. Odoo's
Cyclos account therefore needs to view the groups of users; to set
addresses, it also needs to view hidden addresses and to manage their
visibility (else Cyclos may show the addresses Odoo creates hidden).

### Cyclos group of new wallets

The ``Cyclos groups of new wallets`` rules of the currency choose the
Cyclos group in which Odoo creates the user of a new wallet. Each rule
has a priority, a domain on the holder (the contact of the wallet) and
one of the Cyclos groups of the currency. Odoo uses the first active
rule, by priority, whose domain matches the holder; it refuses to create
the wallet when no rule matches. For instance:

- priority 5, holders ``[('category_id.name', '=', 'Association')]``:
  group ``associations``;
- priority 10, holders ``[('is_company', '=', False)]``: group
  ``individual``;
- priority 20, holders ``[('is_company', '=', True)]``: group
  ``professional``.

Rules only apply when Odoo creates a Cyclos user: changing them moves
no existing user. Only administrators edit them. The ``Preview the group
of a holder`` button of the currency shows which rule and group a
contact would get, without creating anything.

Updating the module to version 16.0.1.5.0 replaces the former ``Cyclos
group of person wallets`` / ``... company wallets`` settings of each
Cyclos currency by two rules, ``Persons`` and ``Companies``, giving the
same groups.

Updating the module to version 16.0.1.7.0 points each rule to the group
of its currency it named, adding the group to the list if needed: an
internal name, or an id when the name was a number. ``Load groups from
Cyclos`` then completes these groups with their Cyclos id and label.

### Fields of Cyclos users

**Digital currencies → Configuration → Cyclos mappings** lists named,
copyable mappings. A mapping belongs to one currency and contains ordered
lines giving a Cyclos field, a value computed from the wallet
(``res.partner.backend``), and optional Cyclos groups. On the currency's
**Cyclos user fields** tab, **Mapping used to create wallets** selects the
mapping Odoo uses to create Cyclos users and to compute the fields of
existing ones. **Mappings** lists the currency's mappings.
Wallet creation requires a selected
mapping. Odoo sends no name, e-mail, login or address that no line gives.

Odoo sends the computed fields when it creates the Cyclos user, then each
time they change, and when the ``Synchronize to Cyclos`` button of a
wallet, or ``Synchronize all Cyclos users`` of the currency, is used.

A new Cyclos currency gets an elected mapping with these lines, giving what Odoo sent before the
lines existed (the e-mail address Odoo needs anyway, to send the new
member their login):

- ``name``: ``partner_id.name``; ``email``: ``partner_id.email``;
- ``address.name``: ``partner_id.name``; ``address.addressLine1``:
  ``partner_id.street``; ``address.addressLine2``:
  ``partner_id.street2``; ``address.zip``: ``partner_id.zip``;
  ``address.city``: ``partner_id.city``;
- ``address.location.latitude`` / ``address.location.longitude``: the
  coordinates of the contact, when it has some (Odoo stores none as
  0, 0).

There is no ``username`` line: Cyclos instances generating the login
ignore it when creating a user, and such a line would change the login
of every existing member. A Cyclos instance that does not generate it
needs a line, such as ``partner_id.id``.

Before creating a user, Odoo checks that the lines of its group give a
value to every field Cyclos requires for that group (``data-for-new``:
``name``, ``username`` unless Cyclos generates it, ``email`` when
required, the required custom fields, and the address with its required
fields when Cyclos requires an address or the lines give one), and
refuses naming the missing ones. When updating a user, it refuses to
empty such a field; a required field that no line gives keeps its
Cyclos value.

- **Cyclos field**: ``name``, ``username``, ``email`` (fields of the
  Cyclos user itself), the internal name of a custom field
  (``GET /api/users/{user}/data-for-edit`` lists them), or
  ``address.<field>`` for a field of the default address of the user
  (see below). Phones, images and account numbers cannot be set.
- **Value**: the name of a field of the wallet (``cyclos_login``), or a
  Python expression where the fields of the wallet are names and
  ``record`` is the wallet (``partner_id.city``,
  ``partner_id.create_date.date()``, ``"constant"``). A value starting
  with ``=`` is always an expression. Expressions run in Odoo's sandbox
  and can only read fields: methods of records are refused.
- **Cyclos groups**: the groups whose users get the line; empty for all
  groups. Lines shared by all groups are written once, and only what
  differs names groups: for the users of a group, a line naming the
  group replaces the line of the same Cyclos field for all groups. A
  Cyclos field has at most one line for all groups, and one line per
  group. Odoo uses the group of the wallet (see Cyclos groups above); a
  wallet whose group Odoo does not know yet gets the lines for all
  groups until Odoo reads its group.
- The result is sent as text: an empty field gives an empty value (which
  empties the Cyclos field), booleans give ``true`` / ``false``, dates
  their ISO form. A Cyclos field that is not listed is left as it is.

When updating a user, Odoo reads its current fields from Cyclos and
sends them back with the computed ones. Cyclos silently ignores a field
its permissions do not let Odoo's account set, so Odoo refuses to send
such a mapping, naming the fields (``profileFieldActions`` of
``data-for-new`` when creating, of ``data-for-edit`` when updating): a
field may be settable at creation only. Cyclos may also refuse changes:
``username`` is the member's login (generated by some Cyclos instances),
``email`` may be required or need a validation by the member, a required
custom field cannot be emptied, and a choice field expects the internal
name of one of its values. When synchronizing all users, a refused user
gets the error in its wallet history and the others are still updated.

The ``address.<field>`` lines give the default address of the Cyclos
user: ``address.name`` (its label), ``address.addressLine1``,
``address.addressLine2``, ``address.street``,
``address.buildingNumber``, ``address.complement``, ``address.zip``,
``address.poBox``, ``address.neighborhood``, ``address.city``,
``address.region``, ``address.country`` (ISO code, such as
``partner_id.country_id.code``), ``address.location.latitude`` and
``address.location.longitude``.

- Odoo updates the default address of the user (``PUT
  /api/addresses/{id}``), keeping its fields that are not listed, its
  visibility to other members, and its position when no coordinate is
  listed. A user without address gets one (``POST
  /api/{user}/addresses``), hidden from other members, once a field
  other than its label and position has a value. Odoo never deletes an
  address.
- The position needs both coordinates, or neither: when both are empty,
  Odoo removes the position and Cyclos locates the address itself.
- Cyclos empties the fields of an address that its address
  configuration does not use (``enabledFields`` of ``GET
  /api/addresses/{id}/data-for-edit``), so Odoo refuses to send them,
  naming them.
- Odoo checks everything before sending anything. When the address
  fails after Cyclos accepted the fields of the user, Odoo records
  nothing as sent: the next sending sends both again.

Odoo keeps the computed fields on the wallet, and follows the fields
the computation reads: ``Watched fields`` of the tab lists them, as paths
from the wallet (``partner_id.city``). When one of them changes, in any
way (form, import, computation), Odoo computes the fields of the wallets
reading it again, and those whose result changed are sent to Cyclos by
the scheduled action "Wallet: send the Cyclos user fields that changed".
Saving the change does not wait for Cyclos: Odoo wakes the action up
when the change is saved (it needs cron workers, ``--max-cron-threads``
above 0), and the action also runs every hour. So:

- changing the elected mapping or its lines changes every Cyclos user of the
  currency whose computed fields change, within minutes; so does a
  change of the group of a wallet, when Odoo reads it from Cyclos (a
  group changed in Cyclos alone sends nothing until Odoo sends the
  fields of that user for another reason, or ``Synchronize to Cyclos``
  is used);
- a mapping that fails for a wallet does not prevent saving what it
  reads: the error is shown on the wallet, which is not sent;
- values that Cyclos (or the check of editable fields) refuses are
  recorded on the wallet, with its error in its history, and are not
  sent again until they change or ``Synchronize to Cyclos`` is used;
  values not sent because Cyclos could not be reached are sent by a
  later run;
- Odoo only follows the branch an expression took: in ``a if b else c``,
  the fields of ``c`` are followed for the wallets where ``b`` is false.
  When a wallet starts reading a field that was not followed yet, Odoo
  rebuilds its registry so as to follow it, as when the lines change
  (each Odoo process reloads it at its next request); a change saved
  through another process in the meantime is caught when a field of the
  wallet changes again.
- Odoo refuses lines reading a field whose changes it cannot follow: one
  reached through a field that cannot be searched (``partner_id.self``),
  or one computed without dependencies.

Updating the module to version 16.0.1.6.0 records the current computed
fields of existing wallets as sent: the update itself sends nothing.

Version 16.0.1.14.0 moves existing lines to a mapping named after each
currency and elects it. Empty tables get the default lines above. Upgrades
from before 16.0.1.8.0 also add defaults for fields not already mapped.
The update itself sends nothing. Odoo computes the added lines for a
wallet the next time a field it reads changes, and then sends them: the
name, e-mail and default address of that member are replaced by those of
their contact in Odoo. Remove the lines Odoo must not send before that.
On a Cyclos instance whose address configuration does not use
``addressLine2``, Odoo refuses to send the members' fields until the
``address.addressLine2`` line is removed.

### Creating Cyclos wallets from Odoo

Cyclos sends no e-mail when Odoo creates a wallet user, and the member
never receives a password by e-mail:

1. Odoo creates the Cyclos user with a random password of 32 letters
   and digits, marked as to be changed, and asks Cyclos to skip its
   activation e-mail. Odoo keeps that temporary password on the wallet,
   readable by administrators only, and stores the login Cyclos returns
   (Cyclos may generate it) as ``Cyclos login``.
2. Odoo e-mails the member (template "Cyclos wallet: set your password")
   their login and a link to Odoo (``/cyclos/set-password/<token>``).
3. When the member follows the link, Odoo opens a session of the member
   in Cyclos with the temporary password, on the channel of the Cyclos
   web interface (``main``), and redirects the member to that interface
   (``Cyclos web address`` of the currency) with this session. Cyclos
   asks the member for their new password only: no code, no old
   password. The password the member chooses never passes through Odoo.
4. Odoo forgets the temporary password only once Cyclos reports the
   member's password as ``active``: when the link is followed again, and
   every hour (scheduled action "Wallet: forget Cyclos temporary
   passwords replaced by holders"). Until then the link keeps working;
   afterwards, it leads to the Cyclos login page.

The ``Send password setup e-mail`` button of the wallet sends a new link,
which replaces the previous one, as long as the member has not chosen
their password. Odoo refuses to create a wallet while the currency has
no ``Cyclos web address``, or for a partner without an e-mail address.

After choosing their password, the member stays on the Cyclos home
page. To send them on to Odoo instead, set ``Cyclos page after the
password is chosen`` on the currency to the internal name of a Cyclos
content page that redirects to Odoo: Odoo adds
``returnTo=page-content!page=<internal name>`` to the link, and Cyclos
opens that page once the password is chosen. Cyclos only accepts its own
pages there, and Odoo cannot create the page through the Cyclos API: a
Cyclos administrator creates it once, in Content > Menu and pages, for
the configuration of the member groups:

- add a menu item of type "Content page", with an internal name (for
  instance ``odooRedirect``);
- as content, in source mode, HTML such as the following, where
  ``odoo.example.org`` is the address of Odoo (Cyclos ignores
  ``<script>`` and ``<meta http-equiv="refresh">``, but runs the
  ``onerror`` attribute of an image):

    ```html
    <p>Redirecting to your account…</p>
    <img src="/nonexistent.png" onerror="window.location='https://odoo.example.org/my/home'">
    <p><a href="https://odoo.example.org/my/home">Continue</a></p>
    ```

The Cyclos instance must:

- give the channel of its web interface (``main``, "Main web" /
  "Site web principal") an access password: the login password type.
  Odoo opens the member's session on that channel;
- give the registration groups an initial status that lets their users
  log in (``active``);
- accept the temporary password: the password type must allow at least
  32 characters.

Odoo needs no Cyclos e-mail, so the Cyclos server's ability to send
e-mails does not matter for this.

### OAuth Configuration

Source: [Cyclos OAuth wiki page](https://wiki.cyclos.org/index.php/OpenID_Connect_-_OAuth2)

All url should be with `https://` in front.

Follow instruction to:

- Enable channel as a valid way to users to authenticate
- Create a client configuration (Users / OAuth Client)

  - name: as you want, no real use.
  - Client id: can choose anything
  - Permissions OpenID Connect, Basic profile information
  - Read e-mail address
  - return url: (probably don't need all of them)

    ```
    https://${ODOO_URL}/my/home
    https://${ODOO_URL}/auth_oauth/signin
    https://${ODOO_URL}/my/web
    ```

In _odoo_: General Settings, search for 'OAuth providers'. Create one with:

- Same client-id then the one used in Cyclos
- scope: "openid profile email" (space separated). Odoo first looks for
  the Cyclos wallet (``res.partner.backend``) whose Cyclos id is the
  logged-in Cyclos user: its partner's user is used, or created on that
  partner. Without such a wallet, Odoo needs the e-mail to find an
  existing account (see below) or to create a new user, and to create
  the ``res.partner.backend``. Cyclos only returns the e-mail in the
  ``userinfo`` response when the ``email`` scope is requested AND the
  e-mail is enabled in the "My profile fields" of the user's product.
- auth: ``${CYCLOS_URL}/api/oidc/authorize``
- validation: ``${CYCLOS_URL}/api/oidc/token``
- data: ``${CYCLOS_URL}/api/oidc/userinfo``

Only the client id will be used

### Cyclos logins carrying the e-mail of an existing account

A Cyclos user may put any e-mail on their Cyclos profile, and Cyclos may
not check it: the e-mail of a Cyclos login proves nothing. When a Cyclos
login has neither a linked Odoo user nor a wallet of its Cyclos id, but
its e-mail is the login or e-mail of an Odoo user, or the e-mail of a
contact without user, Odoo links nothing and refuses the login:

1. Odoo records the request (``cyclos.link.request``, readable by
   administrators) and e-mails that address (template "Cyclos login:
   confirm the link to your account") a link to
   ``/cyclos/link/<token>``. The login page says that a link was sent.
   Odoo does this only for a Cyclos login started from the login page
   of the same browser (the OAuth state carries a nonce of its Odoo
   session): a Cyclos login forged into someone else's browser, for
   them to confirm, is refused.
2. The link works once, for one hour, only in the browser that logged
   in with Cyclos, and only while the address is still that of the
   account: opened elsewhere (another browser, a mail scanner, the
   owner of the address who did not log in), it binds nothing and
   stays usable.
3. Followed in that browser, it gives the contact the wallet of that
   Cyclos id. The next Cyclos login finds the contact by this wallet:
   its user is linked to the Cyclos account, or created on the contact.

Odoo sends at most 3 such e-mails per contact and per hour. A Cyclos login
whose e-mail matches no Odoo account still creates a new user, as
before.

This leaves the existing links alone: users linked to a Cyclos account
by e-mail before this check existed stay linked, and a wallet manager
who writes a Cyclos id on a wallet decides who that Cyclos account logs
in as.

A member (portal user) who logs in with Cyclos lands on their portal home
(``/my/home``), where Odoo would otherwise send them to the website home
page. A page explicitly asked for (``/web/login?redirect=...``) is kept.

Note: You must install `lcc_cyclos_base` module that corrects OAuth
implementation in odoo.



## Known issues / Roadmap


## Bug Tracker


Bugs are tracked on `GitHub Issues
<https://github.com/Lokavaluto/lokavaluto-addons/issues>`_. In case of trouble, please
check there if your issue has already been reported. If you spotted it first,
help us smashing it by providing a detailed and welcomed feedback.

## Credits


### Images


* Lokavaluto: `Icon <https://lokavaluto.fr/web/image/res.company/1/logo?unique=f3db262>`_.

### Contributors


* Stéphan SAINLEGER <https://github.com/stephansainleger>
* Nicolas JEUDY <https://github.com/njeudy>
* Lokavaluto Teams

### Funders
-------

The development of this module has been financially supported by:

* Lokavaluto (https://lokavaluto.fr)
* Mycéliandre (https://myceliandre.fr)
* Elabore (https://elabore.coop)

### Maintainer
----------

This module is maintained by LOKAVALUTO.

LOKAVALUTO, is a nonprofit organization whose
mission is to support the collaborative development of Odoo features and ecosystem for local complementary currency organizations.


