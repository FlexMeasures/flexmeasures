.. _plans-and-rate-limiting:

Plans and rate-limiting
=======================

FlexMeasures rate-limits its API, to protect the server against clients which ask for more than their fair share ―
in particular against clients which re-trigger expensive computations like scheduling in a tight loop.

Two limits apply. A default limit applies to every API endpoint, and a stricter limit applies to the endpoints
which trigger scheduling and forecasting. Requests which exceed a limit are answered with a ``429`` status code,
and a ``Retry-After`` header telling the client how long to wait.

Counts are kept in Redis (see :ref:`redis-config`), so that all your workers share them. If Redis cannot be
reached, FlexMeasures lets requests through rather than refusing them.

Both limits are configured server-wide, and can be overridden per account by putting the account on a plan.
The settings themselves are documented under :ref:`rate-limiting-config`.

.. note:: Neither limit applies on a play server (see :ref:`modes-dev`), which is the mode for running
          simulations ― precisely the tight trigger loop the trigger limit exists to stop. This is about
          the play mode, not about running in development: a development server rate-limits like any other,
          so that the limits do not first surface once they are live.


How the two limits count
-------------------------

- The **default limit** counts *every* request, including the ones we refuse.
  The limiter runs before authentication, so requests without valid credentials are counted, too (per IP address, as there is no account to count them against).
  This is what bounds a client who keeps sending requests we refuse.
- The **trigger limit** only counts triggers we *accepted*.
  It exists to protect the expensive computation which a trigger sets in motion,
  and a request we rejected ― because its payload did not validate, or because the asset belongs to someone else ― cost us no computation.
  In other words, a client who made a mistake in their flex-model does not pay for it out of their scheduling budget (they still pay for it out of the default one).

The default limit is counted per account: all users and integrations of an account share one budget, which is the budget the account's plan sets.
By an integration, we mean anything which calls the API with an auth token rather than through the UI, such as a customer's EMS connector, a gateway pushing meter data, or a script built on the `FlexMeasures Client <https://github.com/FlexMeasures/flexmeasures-client>`_.
FlexMeasures has no such entity: every token belongs to a user, so to the server, an integration is a user's token being used by a machine.
The UI is the exception. UI pages fetch their data from the API using the session of the logged-in user rather than with an API token.
Those requests count against a budget per user (``FLEXMEASURES_UI_RATE_LIMIT``, see :ref:`rate-limiting-config`), which is not part of the account plan.
That way, an integration which uses up its account's budget does not lock the account's users out of the UI,
and browsing the UI does not spend the budget the account's integrations need.
Triggers count against the trigger limit, whether they come from the UI or from an integration.
A user of a consultancy account counts against the consultancy's own account, also when acting on a client account's assets,
as it is the consultancy's integration which makes those requests.

The trigger limit is counted per account: all users and assets of an account share one budget.
A plan belongs to an account, so this lets you tell an account, in one number, how much it has left.

.. _rate-limiting-reset:

Resetting an account's rate limits
-----------------------------------

When an account ran into a rate limit, and its integration has since been fixed, it need not wait out the rest of the window.
Reset its rate limits with ``flexmeasures edit reset-rate-limit``:

.. code-block:: bash

    $ flexmeasures edit reset-rate-limit --account 3

This resets the account's default limit and its trigger limit (see above).
Pass ``--limit default`` or ``--limit trigger`` to reset just the one.
Each limit is counted per account, so a reset gives the account a fresh budget.

A limit the account is exempt from (``"unlimited"``) has nothing to reset, and the command says so.

Finding out who hit a limit
----------------------------

A budget is shared by everyone it counts (an account's users and integrations, for instance),
so a ``429`` alone does not tell you which of them used it up.
That is why each refused request is logged as a warning, saying which limit was hit (and what it allows),
who made the request (their account and user, or their IP address if they were not logged in),
and which endpoint they called (and, for the trigger limit, about which asset).
For example:

.. code-block:: text

    Refused a request for hitting the trigger rate limit (10 per 5 minute): account 3, user 12, asset 41, POST /api/v3_0/assets/41/schedules/trigger (AssetAPI:trigger_schedule).

These warnings only show up when ``LOGGING_LEVEL`` is ``"WARNING"`` or lower (see :ref:`configuration`).
Note that a production server only logs errors by default, so you need to set it explicitly there.

To see what spent a budget before it ran out, set ``LOGGING_LEVEL`` to ``"DEBUG"``:
each trigger which counts against the trigger limit is then logged, with the same details.

.. note:: The recurring runs of automations queue their jobs from within FlexMeasures, rather than calling the API,
          so they are not rate-limited, and do not show up in these logs.
          Running an automation on demand (``POST /api/v3_0/assets/<id>/automations/<automation-id>/trigger``) is a trigger like any other,
          and is logged as one.

.. _rate-limiting-plans:

Managing plans
---------------

Individual accounts can be given their own limits, which take precedence over the server-wide settings, by putting
the account on a plan. A plan (``flexmeasures.data.models.user.Plan``) bundles the rate limits and quotas which
apply to the accounts assigned to it, so that it can be shared as a tier (say, "Free" and "Pro").

Create a plan with ``flexmeasures add plan``:

.. code-block:: bash

    $ flexmeasures add plan --name Pro --trigger-rate-limit "60 per 5 minutes"

List the plans you created, with the limits each of them sets, using ``flexmeasures show plans``:

.. code-block:: bash

    $ flexmeasures show plans

A plan's ``default_rate_limit`` and ``trigger_rate_limit`` override the server-wide settings
for the accounts on that plan. A field left unset (``None``) falls back to the server-wide setting, so an account
on a plan which only sets ``trigger_rate_limit`` is treated like everybody else for all other requests. Use the
value ``"unlimited"`` to exempt an account from a limit altogether.
Each field holds one limit, like ``"60 per 5 minutes"``, as do the server-wide settings.

Edit a plan with ``flexmeasures edit plan``, which identifies the plan by its ID (so that ``--name`` can rename it),
and changes only the fields you pass:

.. code-block:: bash

    $ flexmeasures edit plan --id 2 --trigger-rate-limit "120 per 5 minutes"

A lowered rate limit applies to new requests immediately, whether it comes from a plan or from the server-wide settings.

To have accounts on a plan fall back on the server-wide setting again, clear the field rather than setting it:

.. code-block:: bash

    $ flexmeasures edit plan --id 2 --clear trigger-rate-limit

Retiring a plan
^^^^^^^^^^^^^^^^

A plan usually reflects a contractual agreement, so rather than editing a plan on which there are already accounts,
retire it and create the plan you want to offer instead:

.. code-block:: bash

    $ flexmeasures edit plan --id 2 --legacy

A legacy plan keeps applying to the accounts already on it, but is no longer offered when assigning a plan.
Bring it back with ``--no-legacy``.

Assigning an account to a plan
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Admins assign an account to a plan from the account page in the UI, or through the API:

.. code-block:: bash

    PATCH /api/v3_0/accounts/<id>       {"plan_id": 2}

Which plan an account is on decides what it may ask of the server, so only platform admins may change it.

Quotas
-------

Set quotas with ``flexmeasures add plan`` or ``flexmeasures edit plan``.
Use ``--max-users`` for active users, ``--max-assets`` for assets including sub-assets, and ``--max-clients`` for client organisations.
An unset quota is unlimited. To clear a quota, use ``--clear`` with its option name, for example ``--clear max-assets``.
Deactivating a user frees a seat. Creating or reactivating an active user requires a free seat.
New assets and client organisations are refused when their organisation has reached its quota.
A plan with ``--max-clients 0`` also prevents granting consultancy roles.
If an organisation has three assets and its quota drops to two, it keeps all three.
It can add another asset once it owns fewer than two.

The API returns HTTP 422 when an operation exceeds a quota.
Plugins and connectors that write through the ORM can get ``flexmeasures.data.services.plan_quotas.PlanQuotaExceeded`` when the session flushes.
A worker job can catch this exception, roll back the transaction and report the quota error to the operator.

Platform administrators are subject to quotas too. They can raise a quota or assign the organisation a plan with a higher limit.

.. warning:: Assigning a more restrictive plan to an existing organisation, or lowering quotas on its current plan,
             can leave its usage at or above the new limits.
             Existing active users, assets (including sub-assets), client links and consultancy roles remain in place.
             Adding or transferring assets or clients, and adding or reactivating users,
             can then be refused until usage falls below the relevant limit or the plan changes.
             With ``--max-clients 0``, new clients and consultant roles are refused even if the organisation had none before.
             The plan tooltip on the organisation's page shows its current usage against each quota.

             Creating a plan does not assign it to any organisation.
             Editing an existing plan applies its new limits immediately to **every** organisation on that plan.
             Plan assignments through the organisation UI or API appear in its audit log.
             Editing a shared plan records the changes in the audit log of each organisation on that plan.

.. note:: Changing an organisation's rate limit (by editing its plan, or moving it to another plan) orphans the counters it has in Redis,
          because the limit's amount is part of their key (the old keys simply expire).
          So the organisation may get a fresh budget for the remainder of the current window.
          Harmless, but worth knowing when you wonder why a plan change handed someone a clean slate.
