=============================
lcc_lokavaluto_app_connection
=============================

Lokavaluto mobile application connection module, to communicate the Odoo
database data needed for the Local Currency mobile app
It's part of Lokavaluto Project (https://lokavaluto.fr)

Installation
============

Just install lcc_lokavaluto_app_connection, all dependencies
will be installed by default.

Utilisation
============

You can choose to allow sending allocation to individuals or not
Go to "Settings">"Digital Currency">"allow credit request only to company"

Payment-based immutability
==========================

A credit request is locked as soon as a payment transaction linked to its
sale order or invoice is recorded in Odoo (``authorized`` or ``done``
state). Its amount, wallet, sale order, requester and credit aggregation
settings can no longer be modified, and the request cannot be deleted.
Archive it instead.

The lock intentionally ignores the states of the sale order and the
invoice: those documents may be stale or not yet committed while the
payment is being processed. Fields added by other modules are not locked
by default.

Known issues / Roadmap
======================

Bug Tracker
===========

Bugs are tracked on `GitHub Issues
<https://github.com/Lokavaluto/lokavaluto-addons/issues>`_. In case of trouble, please
check there if your issue has already been reported. If you spotted it first,
help us smashing it by providing a detailed and welcomed feedback.

Credits
=======

Images
------

* Lokavaluto: `Icon <https://lokavaluto.fr/web/image/res.company/1/logo?unique=f3db262>`_.

Contributors
------------

* Stéphan SAINLEGER <https://github.com/stephansainleger>
* Nicolas JEUDY <https://github.com/njeudy>
* Lokavaluto Teams

Funders
-------

The development of this module has been financially supported by:

* Lokavaluto (https://lokavaluto.fr)
* Mycéliandre (https://myceliandre.fr)
* Elabore (https://elabore.coop)

Maintainer
----------

This module is maintained by LOKAVALUTO.

LOKAVALUTO, is a nonprofit organization whose
mission is to support the collaborative development of Odoo features and ecosystem for local complementary currency organizations.
