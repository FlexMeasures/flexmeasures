.. _admin:

**************
Administration
**************

The administrator can see assets and users here.

Assets
------

Listing all assets:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_assets.png
    :align: center
..    :scale: 40%



Users
-----

Listing all users:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_users.png
    :align: center
..    :scale: 40%


Viewing one user:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_user.png
    :align: center
..    :scale: 40%


.. _admin_notifications:

Notifications
-------------

Admins can notify users by email, for instance about downtime or a new release, with the envelope icon in the menu.
Give the notification a title (the subject of the email), choose its type and write the text.
**Send** emails everyone who is subscribed to that type, each in an email of their own.
Until then, the browser keeps what you typed as a draft.

There are two types of notifications: *Downtime* and *New releases*.
Account admins are subscribed to both, until they unsubscribe. Other users can subscribe themselves.
Users do so in the *Notifications* dialogue on their own user page (``/logged-in-user``), and account admins can do it for the users in their account, on the page of that user.

Below the form is a link to the notifications which were sent before. Click on a title to read the text.

Sending emails requires the mail settings (see :ref:`mail-config`).


.. _admin_connectors:

Connectors
----------

When the host configured connector daemons, or lets organisations add their own (see :ref:`connectors-config`), admins find a **Connectors** item in the menu.
The list shows every connector with a health badge (*ok*, *degraded* or *unreachable*) and how many devices are paired and connected right now.
A connector which an organisation added itself is listed with its asset and whether it is connected right now; its own page shows the rest.
A connector that cannot be reached is shown as such, with the reason, rather than breaking the page.

A connector's own page shows what its daemon reports: the endpoint name, node ID and certificate fingerprint it presents to devices,
its pairing URL and deployment, the paired devices (with a link to the FlexMeasures asset each device maps to, once it connected for the first time,
whether it is connected now, when it was last seen and under which control type) and the recent pairing attempts.

Pairing a new device starts with the **New pairing code** button. The page then shows the one-time code in large print,
the QR code to scan instead of typing it, the certificate fingerprint to compare with what the device shows before confirming the pairing,
and a countdown to the code's expiry. A daemon hands out a code at most every few seconds, so a second click within that time shows a message instead of a code.

Devices which found the connector by themselves and wait to be paired (S2 Connect long polling) are listed under **Waiting to pair**, when the daemon supports it.
Type the code a device shows and press **Pair**: the connector sends it to the device, which pairs on its next poll if the code is right.
The connector cannot check the code itself, so a wrong code only shows as a failed or expired attempt under **Recent pairing attempts**.
If the device shows no code yet, press **Ask the device for its code**: the connector asks the device, on its next poll, to show its pairing code, which you then type in its row.
A device which asked the connector for a code instead shows that code in its row, for you to accept on the device (**Cancel** withdraws it).

**Unpair** (after confirmation) tells the daemon to forget a device, closing its session if it has one. The device's asset in FlexMeasures is kept, with its data.

Platform admins see and do all of this; admin readers see the pages but none of the buttons.
A connector which is coupled to an asset can also be managed from the :ref:`connectors page of that asset <view_asset_connectors>`, by the admins of its organisation.
Each form on the page carries a CSRF token, so a page elsewhere cannot make an admin's browser pair or unpair devices;
a form left open for over an hour (Flask-WTF's ``WTF_CSRF_TIME_LIMIT``) is refused with a request to reload the page.
