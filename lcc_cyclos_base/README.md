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

The ``Cyclos user fields`` tab of the currency lists fields of the Cyclos
users that Odoo computes from their wallet (``res.partner.backend``):
each line gives a Cyclos field and a value. Odoo sends them when it
creates the Cyclos user. For existing users, every update goes through
a stored synchronization plan. The mapping lines are the only source of
the fields
of Cyclos users: Odoo sends no name, e-mail, login or address that no
line gives.

A new Cyclos currency gets these lines, giving what Odoo sent before the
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
  empties the Cyclos field only when ``Never empty fields in Cyclos`` is
  off), booleans give ``true`` / ``false``, dates their ISO form. A
  Cyclos field that is not listed is left as it is.

**Create plan Odoo → Cyclos**, on a wallet for that wallet and on a currency
for all its wallets in scope, creates and opens a manual plan for the
eligible wallets. Neither button sends changes. Odoo builds a
single-wallet plan immediately; the scheduled action builds larger plans in
batches.

Open saved plans from **Digital currencies → Configuration → Cyclos
synchronization plans**, or with the **Plans** button of the currency's
**Cyclos user fields** tab or of a wallet. The screens are read-only.
Inspect the **Users** and **Field changes** tabs before choosing **Apply**,
which sends or queues the ready entries to the destination shown. **Rebuild**
compares fresh values without sending changes. **Delete** removes only plans
without protected attempts. The user summary classifies each wallet by its
latest attempt; the field and entry totals include retained attempts.

Building uses GET requests only. Each entry stores the wallet's computed
values, the exact ordered write requests, and one line per changed mapped
field, with the old Cyclos value, the Odoo value, and the action (fill,
replace or empty). Unchanged values need no write. Applying a built entry
sends its stored requests unchanged. Single-wallet apply is immediate;
multi-wallet apply is queued in batches. Applied entries retain the old
values for undo.

Three settings in the currency's **Cyclos user fields** tab govern plans:

- **Synchronization scope** is a wallet domain. The default `[]` allows
  every existing Cyclos wallet of this currency. Preview on an excluded
  wallet is refused. If the wallet no longer matches at apply time, its
  entry becomes stale without sending anything.
- **Automatic synchronization** is off by default, including on upgrade.
  Odoo still marks changes to send, but only creates automatic entries when
  the switch is on and the wallet matches the scope. Manual plans do not
  require the switch.
- **Never empty fields in Cyclos** is on by default. When Odoo's value is
  empty and Cyclos already has a value, the plan records a `keep` line and
  preserves Cyclos's value, including required fields and address coordinates.
  A plan with only kept differences sends nothing but still marks the wallet's
  computed values as sent. Turn this setting off to permit emptying optional
  fields; attempting to empty required fields is still refused.

An entry starts pending, becomes ready when built, and can be queued for
application. Odoo stores each HTTP body as text and replays that exact text.
A change to the connection URL, login or login type makes the entry stale.
A change to the
wallet's computed values makes the entry stale before any write. Cyclos
also refuses outdated user or address versions (`409 staleEntity`),
which marks the entry stale if no write was accepted. An address creation
has no version, so Odoo checks that the user still has no address before
sending and rechecks just before the POST if a user PUT came first. Cyclos
does not make the GET and POST atomic.

Each entry records the number of requests Cyclos accepted. A later refusal
leaves it partially applied; a write with no HTTP answer leaves the outcome
uncertain. Cron commits a sending marker before the first write and saves an
accepted prefix before sending the next request. If a later run finds the
marker, it marks the entry uncertain rather than replaying it. Inline apply
cannot commit the caller's transaction: if the worker dies after Cyclos
accepts a write, the entry stays ready, and a new apply ends stale when its
version or address precondition is checked.

Applied entries with writes and partial or uncertain attempts retain their
requests, snapshots and lines. Rebuilding reads again in a new entry for that
wallet; other attempts can be rebuilt in place. A plan with a retained attempt
cannot be deleted. Rebuild itself sends no changes.

Cyclos silently ignores a field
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
- Cyclos empties fields that its address configuration does not use whenever
  it saves the address, even for unmapped fields. When an address PUT would
  erase an existing value this way, the builder refuses the entry if
  **Never empty fields in Cyclos** is on. Otherwise it shows each erasure
  in the plan.
- Odoo checks everything before sending anything, then sends the user
  request before the address request. Cyclos applies them separately:
  an address failure does not roll back an accepted user update. Odoo
  does not mark the entry applied; a rebuild compares the remaining
  differences against the current Cyclos values.

Odoo keeps the computed fields on the wallet, and follows the fields
the computation reads: ``Watched fields`` of the tab lists them, as paths
from the wallet (``partner_id.city``). When one of them changes, in any
way (form, import, computation), Odoo computes the fields of the wallets
reading it again. The scheduled action "Wallet: send the Cyclos user
fields that changed" builds and applies automatic plans in the same run
for wallets marked to send. This is separate from previewing manually.
The same action also handles queued manual work. Synchronization calls use
a 30-second timeout. If Cyclos is unreachable for a currency, cron skips
the remaining entries for that currency in this run and continues with the
others. Fresh work is selected before automatic retries. Turning automatic
sync off parks the remaining automatic entries without clearing their changes.
Saving the change does not wait for Cyclos: Odoo wakes the action up
when the change is saved (it needs cron workers, ``--max-cron-threads``
above 0), and the action also runs every hour. So:

- changing the lines of the tab changes every Cyclos user of the
  currency whose computed fields change, within minutes; so does a
  change of the group of a wallet, when Odoo reads it from Cyclos (a
  group changed in Cyclos alone sends nothing until Odoo sends the
  fields of that user for another reason, or the wallet preview
  is used);
- a mapping that fails for a wallet does not prevent saving what it
  reads: the error is shown on the wallet, which is not sent;
- values that Cyclos (or the check of editable fields) refuses are
  recorded on the wallet, with its error in its history, and are not
  sent automatically again until they change; a manual plan can be rebuilt
  and applied explicitly;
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

The migration introduced in 16.0.1.8.0 adds the default lines above to each
Cyclos currency, skipping fields it already maps. When upgrading to the
current version, changed computed values may be marked to send, but no
automatic plans are created until **Automatic synchronization** is turned on.
Review or remove unwanted mapping lines and set the scope before enabling it.
On a Cyclos instance whose address configuration does not use
``addressLine2``, Odoo refuses to send the members' fields until the
``address.addressLine2`` line is removed.

### Importing Cyclos fields into Odoo

Use a manual import to populate Odoo from an existing Cyclos installation
with **Automatic synchronization** off. Odoo refuses both building and applying
an import while it is on. **Create plan Cyclos → Odoo** builds a plan for
one existing wallet when used on that wallet, and queues a plan for the
currency's existing wallets in scope when used on the currency's **Cyclos
user fields** tab. Both buttons open the plan, whose
notes list skipped mapping lines and why. Each entry records its own
differences and skipped mappings as it is built. No contacts or wallets are
created or deleted.

Imports use the same mapping table as exports. A line can be reversed if
its value is a plain writable, stored scalar field of the wallet or its own
contact, for example `cyclos_login` or `partner_id.firstname`. A leading `=`
is accepted for a plain path. Computed fields are never imported, even if
Odoo provides an inverse. Only `cyclos_login` can be imported on the wallet;
structural, signup, and access-restricted contact fields are excluded. Odoo
also skips address and commercial fields that it would propagate to another
contact, and skips fields that Cyclos did not report. An explicitly empty
value is different from an absent field. When two eligible lines in the wallet's
group target the same field, the first in mapping order wins.

**Synchronization scope** and **Never empty fields in Cyclos** also apply
to imports: with never-empty enabled, an empty Cyclos value does not erase
an existing Odoo value. Applying the plan compares each destination against
its saved before-value. A field that already matches the planned value is
skipped; a different intervening change makes the entry stale without
writing anything. Odoo applies the remaining changes together, retains the
before-values for undo, and makes no Cyclos request during apply.

Imports are always requested manually. The queue builds in the plan creator's
name and applies in the name of the user who queued it, each with the companies
selected at that step. If any selected company is no longer allowed, the
entry is refused. The queue does not grant extra access to wallets or contacts.
Import plans show normalized websites and preserve existing coordinates when
changing an address. If Odoo stores an unexpected change, the entire import
entry is rolled back. Wallet managers can see only their own
plans. Administrators can see all plans. When automatic export is turned
back on, a value that already matches Cyclos is not exported.

The queue holds a separate database transaction open across its work commits
to prevent overlapping runs. To resolve an uncertain automatic export,
an administrator should rebuild the retained plan and apply the fresh export
entry. Applying an older plan or an import does not unblock automatic sending.
An address update whose enabled fields have changed since preview is not sent;
Odoo checks again before the address PUT if a user PUT came first.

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
