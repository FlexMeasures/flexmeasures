.. _reaction_rules:

Reaction rules
==============

A schedule can come with reaction rules, which handle surprises between schedules.
Next to its plan, a device that opts in gets, per slot, a reference and a response curve,
with which it follows a surprise at the connection, such as a passing cloud, a kettle or a car that leaves early, within seconds and without waiting for a new schedule,
as far as that pays and the plan allows.

.. warning::

    Reaction rules are experimental. Their design is not final yet:
    please test them, but expect breaking changes, which may come without a deprecation period.
    The ``react`` field of the flex-model and the ``reaction`` field of the schedule response are not part of the stable API v3,
    so do not rely on them in production yet.

.. contents::
    :local:
    :depth: 1


Why a schedule needs reaction rules
-----------------------------------

A schedule plans each device's power against a forecast of the uncontrolled power at the connection (the base load and generation behind the main meter, which FlexMeasures does not schedule).
That forecast is wrong within minutes.
A new schedule takes tens of seconds and counts against the server's limit on triggers (see :ref:`plans-and-rate-limiting`),
so a controller cannot ask for one at every surprise.
Yet a surprise left alone costs money once exported energy earns less than imported energy costs, as it does where net metering ends,
and it can push a site, or a group of devices, over a capacity the plan kept to.

Whether responding pays, and how far a device may go, depends on what only the scheduler knows:
the prices and where they kink, the site's capacities and the price of breaching them, the plans of the other devices,
and the room each device keeps for its own targets, such as a car's charge by its departure.
So FlexMeasures serves, with the schedule, a rule per device and slot: the device's setpoint for each deviation from what the plan assumed.
The controller evaluates the rule itself, at meter speed, with no new scheduling request,
and asks for a new schedule only when the rules no longer cover what happens (see :ref:`reaction_new_schedule`).

The pictures below show what that is worth on one simulated day, for a household with solar panels and a bidirectional charger,
where exported energy earns far less than imported energy costs, and less than nothing around noon.
They come from an example of the `FlexMeasures client <https://github.com/FlexMeasures/flexmeasures-client>`_ (``examples/reaction_rules_saldering.py``),
in which the forecast, the surprises (a cloud, a sunny spell and the oven), the plan and the curves are made up the way a scheduler would make them,
and the curves are evaluated with the client's own code.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-day.png
    :width: 100%
    :alt: Four rows over one day: the house against its forecast, the net power at the connection with a plain schedule and with reaction rules, the charger's plan and setpoint, and the charger's curve at three moments.

    Following the plan blindly, the charger keeps charging at the planned rate through the cloud, so the house imports,
    and through the sunny spell, so the surplus is exported at a negative price;
    in the evening, it discharges as planned while the oven pushes the house into the peak price.
    With reaction rules, the charger charges less during the cloud, more during the sunny spell, and discharges harder while the oven is on,
    and the connection stays where the plan put it.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-cost.png
    :width: 100%
    :alt: Four bars with the cost of the same day: under net metering, the plan as expected, a plain schedule without net metering, and reaction rules without net metering.

    Without net metering, the plain schedule costs 1.27 EUR more on this day than the plan expected;
    the reaction rules save 0.87 EUR of that.


.. _reaction_opt_in:

Opting in
---------

Reaction rules are opt-in, per device: set ``react`` to true in the device's flex-model (see :ref:`flexibility_configuration`),
in the trigger or in the flex-model stored on the device's asset.
A schedule triggered without it is served exactly as before.

.. code-block:: json

    {
        "start": "2026-11-30T00:00:00+01:00",
        "duration": "P1D",
        "flex-context": {"consumption-price": {"sensor": 7}},
        "flex-model": [
            {
                "sensor": 8,
                "soc-at-start": "20 kWh",
                "soc-min": "10 kWh",
                "soc-max": "60 kWh",
                "power-capacity": "7.4 kW",
                "react": true
            }
        ]
    }


What FlexMeasures serves
------------------------

Each schedule value of a device that set ``react`` comes with an entry of the ``reaction`` array, served by ``GET /api/v3_0/sensors/<id>/schedules/<uuid>``.
Its values share one sign convention with the schedule values: the one the response states as ``sign-convention`` (``consumption-positive`` by default, or ``production-positive``).
That goes for the ``reference``, both axes of the ``curve``, and each group's ``reference`` and ``range``.
A deviation is the uncontrolled power minus the reference in that convention: consumption-positive, a positive deviation is more uncontrolled consumption (or less production).
So a device absorbing a deviation one to one has a slope of -1 in either convention.
The examples below are consumption-positive.
Each entry holds:

- ``reference``: the uncontrolled power the plan is balanced against, in the schedule's unit, uncontrolled as the client sees it: everything at the connection but the devices that set ``react``. Usually this is the power the plan assumed for it: the uncontrolled forecast, plus the plans of the flexible devices that did not set ``react``, so that a device deviating from its plan counts as a deviation. Where a device's operation modes make the plan miss the price kink (the power that would balance the connection falls in a gap between two of its ranges, and the plan sits at the gap's edge), it is the balance point instead: the forecast shifted by the plan's miss, which is the negative of the planned device power where the plan holds the connection at zero, and the capacity minus the planned device power where a capacity binds;
- ``curve``: the device's setpoint for each deviation from the reference, as a list of ``[deviation, setpoint]`` pairs in the schedule's unit and sign convention, with ascending deviations (see :ref:`reaction_curve`). Where the device does not react in a slot, the curve is a single point at the scheduled value, so it gives the plan whatever the deviation.

For example, the schedule of a charger planned at 4.4 kW, served in kW, may come with:

.. code-block:: text

    {
        "start": "2026-11-30T00:00:00+01:00",
        "duration": "P1D",
        "unit": "kW",
        "sign-convention": "consumption-positive",
        "values": [4.4, "..."],
        "reaction": [{"reference": -4.4, "curve": [[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]]}, "..."]
    }

It charges more when the rest of the site uses less than forecast, less when it uses more, down to its lowest charging power of 1.4 kW, and stops beyond a deviation of 3.7 kW.
Devices in a group of their own also get the group's reference, range and, where it has a breach-priced limit, its curve (see :ref:`reaction_groups`).

Where it pays to react hinges on the price kink.
The price kink is the bend in the cost of the connection as a function of its net power:
at 0 kW where importing costs the consumption price and exporting earns only the lower production price, or at a capacity that binds.
A site capacity binds where the plan sits at it, whether it is a hard limit or a breach-priced one (as ``site-consumption-capacity`` and ``site-production-capacity`` are by default),
since crossing a breach-priced limit costs the breach price.
Where the plan breaches such a limit on purpose, it is off that kink: beyond the limit, each kW costs the breach price on top of the energy price, which the plan found worth paying, so the breached limit is no kink beyond it, and the flat stretch of the curve around the plan (see :ref:`reaction_curve`) reaches past it in that direction; on the way back, the cost bends at the limit again, so it bounds that flat stretch on that side.
Only the window's largest breach is priced once more (the peak part of the breach price), so where two or more slots tie at that peak, a rise in one of them raises the peak, while a drop leaves it to the others: the planned connection power is a kink in each of them.
Where the plan traded that peak (a device could have gone further beyond the limit, and one back towards it, but the plan kept them there), the device holds the planned connection power in those slots, so a deviation does not raise the peak.
A slot alone at the peak is no kink: a drop there lowers the peak as much as a rise raises it.
The plan sits on such a kink, so a deviation there is best absorbed by the device.

The curves are computed at the scheduling resolution.
A sensor with a coarser resolution keeps a slot's curve only where the curves of all its sub-slots agree (the same reference and the same curve), and the curve gives the served value at zero deviation;
any other slot gets the mean of the sub-slot references, and a single point at the served value as its curve.

The rules live in the scheduling job's meta data, and so expire with the job.
Reading the rules of a schedule from sensor data, after the job has expired, is not supported yet.


.. _reaction_chain:

Applying the curves in series
-----------------------------

The client evaluates the reaction itself.
Writing ``p`` for the scheduled value, ``meter`` for the measured net power at the connection and ``m_uncontrolled`` for ``meter - Σ device power``,
with ``Σ device power`` the power of the devices that set ``react``: the measured power of each one whose curve is not flat in the slot, and the planned power of the others,
so that a device deviating from its plan while it does not react in that slot counts as a deviation (flexible devices that did not set ``react`` are part of the reference, so the same holds for them),
the deviation is ``m_uncontrolled - reference``, and the device's setpoint for the slot is the curve's value at that deviation.
Where the reference is the forecast, the deviation is zero when the connection behaves as forecast, and the curve gives the plan.
Devices react in series, in the order of the flex-model, each absorbing what the devices before it could not:
the deviation handed to the next device is the deviation minus what the devices before it moved.
So a client needs to know every device that set ``react``, and their order: the flex-model it sent with the trigger says so.
Where ``react`` is set in a flex-model stored on the asset instead, the client finds those devices among the sensors the finished job lists in its result's ``outputs`` (``GET /api/v3_0/jobs/<uuid>``):
they are the ones whose schedule comes with a ``reaction`` array; their order is that of the stored flex-model.
The order is that of the flex-model the scheduler ends up with, merging the trigger's flex-model with the ones stored on assets:
with every flex-model stored on assets, it follows the asset tree (the site first, then each child asset by asset ID, followed by its own children);
where the trigger passes flex-models too, the devices with a flex-model only on their asset come first, and the trigger's devices follow in the trigger's order
(see ``collect_flex_config`` in ``flexmeasures/data/models/planning/__init__.py``).
To set the order, list every device in the trigger: an entry with just its ``asset`` is enough, as the rest of its flex-model then comes from the asset.
With the default joint chain, the total the devices move should not depend on the order, but which device takes a deviation does:
of two equal batteries, swapping their order swaps which of them takes it.
A client that cannot measure one of them, or knows no plan for it, cannot compute the deviation, and should follow the plan.


.. _reaction_curve:

The reaction curve
------------------

The curve is linear between two points and flat beyond its first and last point.
A repeated deviation is a jump between two of the device's operation modes; right at a jump, the setpoint on the side of zero deviation applies, so the device moves only once it must.
A deviation within a rounding error of a jump (FlexMeasures uses 1e-9, in the curve's unit) counts as right at the jump.
A jump at exactly zero deviation has no such side: there, the device keeps its scheduled value (one of the jump's two setpoints).
No segment between two different deviations runs through a hole between the device's modes.
Where the curve jumps between two operation modes, a device (a charger with a minimum power, say) can switch on and off as the deviation changes a little; near a group limit this shows too.
The curve does not damp this.
A client that holds a switch no longer follows the curve, and the limits the curve keeps are then not guaranteed: follow at once any switch away from the planned mode.
Clients must evaluate any curve this way, whatever its number of points, rather than assume a shape: later versions of FlexMeasures may serve curves with more points for the same device.

Where the curve slopes, the device absorbs the deviation; where it is flat, the device lets the deviation pass to the connection, as absorbing it would cost more than letting it through.
For example, a battery planned at 0 kW gets the curve below (consumption-positive): it absorbs a deviation one to one beyond the kinks around its plan, up to its power capacity,
and lets the deviation pass between them.
Served production-positive, the same curve is ``[[-14.5, 5], [-9.5, 0], [2.5, 0], [7.5, -5]]``: both axes negated, and the points in reverse order, so the deviations ascend again.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-battery.png
    :width: 600px

    A battery's curve ``[[-7.5, 5], [-2.5, 0], [9.5, 0], [14.5, -5]]``: absorb, let pass, absorb.

For each deviation, the setpoint is the power, among the device's ranges, that minimises the cost of every commitment the device moves, with every kink at once,
without taking the connection past a hard site capacity: that is a constraint, not a price, so no value the device puts on its energy outweighs it (where no power keeps the connection within it, the one that crosses it least wins).
At the connection, the commitments are the price kink (the consumption price less the production price), breach-priced site capacities (their breach price),
and custom commitments in the flex-context's ``commitments`` (their up price less their down price, at their baseline), such as a stepped tariff.
Custom commitments scoped to some devices count too, taking the other devices they cover to keep their plans.

Against the cost of these commitments stands what the energy is worth to the device itself, its marginal value:
a device without a stock, such as a PV panel, values its power at nothing, as the plan does;
a device with a stock values a kWh more (or less) by the best trade the plan leaves it with another slot, such as charging less later, or discharging more later,
and only where its stock stays within its limits in between (a soft limit counts at its breach price).
That other slot must have room for it, too, also in the groups the device belongs to: a battery cannot make up for energy in a slot where its feeder is already full (see :ref:`reaction_groups`).
Where the plan holds a device strictly within its own bounds, that value equals the plan's marginal price, so a deviation between the kinks around the plan passes.
Where the plan holds it at one of its own bounds, the value may differ: a battery discharging all it can into a dear hour, before a cheap one, keeps discharging when the load drops, rather than holding the import at a capacity.
Likewise, a charger that is off in the plan because its least power does not fit within a site capacity starts to charge once a drop in load makes room for it, if the energy is worth it.
And at a kink the plan sits on, the value decides the side: a curtailed PV panel at an export limit produces more when the load rises, but is not curtailed further to fill an import capacity at a positive price.
For a device with ``operation-modes`` that state a ``charging-efficiency`` or ``discharging-efficiency`` of their own, a kWh has no single value, as it depends on the mode the device moves to.
So the curve weighs each setpoint by what it saves or costs in the rest of the schedule, over every mode the device can run in later, each at its own efficiency, with its stock within its limits throughout:
a heat pump with a backup heater, say, runs its backup on a large surplus if the extra heat lets it leave its compressor off in a later hour.
Hours before the slot count as run by the plan.
A setpoint is a power, and does not say in which mode to run.
Where such modes overlap, or meet at that power, the curve counts on the one that suits the device best there.
A client that runs the device in another one may fill or empty the stock faster than the curve counted on.
The same goes for a client that holds a setpoint back (to keep a group within its range, say) and so ends up in a less efficient mode.
Where several powers cost the same, the one nearest the plan wins.
So at a hard capacity a device jumps to its next mode exactly where its current mode stops keeping the connection within it,
at a breach-priced one where the breach costs as much as over-absorbing past another kink, and on the price kink halfway across the hole.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-charger-kink.png
    :width: 600px

    A charger that is off, or charges between 1.4 and 7.4 kW, on the price kink: staying off and charging 1.4 kW cost the same halfway across the hole,
    so its curve ``[[-7.4, 7.4], [-1.4, 1.4], [-0.7, 1.4], [-0.7, 0]]`` jumps at a deviation of -0.7 kW.

Right after a jump, the device absorbs more than needed, by a margin that shrinks to nothing as the deviation grows towards the next mode.
The peak breach of a breach-priced site capacity (the "any breach" part of its breach price, charged once for the largest breach in the window) counts too, as one more kink:
seen from one slot, with the other slots keeping their plans, it costs its price beyond the largest breach the plan has in the other slots, or beyond the capacity where they breach nothing.
So a device absorbs a deviation that would raise the peak more readily than one that stays within a breach the window has anyway.
Breaches before the schedule's start, such as an earlier peak in the same billing month, are not known to the curve.
Not yet counted in the curve, in a device's value: storage losses (except for a device whose modes state their own efficiencies), commitments on some devices that are priced both ways, and trades through other devices.

The curve says which mode the cost prefers at each deviation; whether and when the device actually changes mode is up to the client's own policy for the device,
such as a minimum time between two mode changes, or a minimum time in a mode, against flapping around a jump.
The curve itself holds no state.

The flat stretch of the curve that contains zero deviation is what an earlier design called the headroom: the deviations the device lets pass, as they cross no kink.
Other flat stretches are not: a device holding a mode at its edge, for example, lets a deviation pass for a while before it jumps, which is not the same as having nothing to gain from absorbing it.
To tell whether the device absorbs a deviation, a client looks at the slope of the curve at that deviation.
A deviation beyond the curve's first or last point leaves the device at that point's setpoint, and the rest of the deviation to the devices after it, or to nobody:
that is the band exit, where a controller triggers a new schedule.

For example, an idle charger that can charge between 1.4 and 7.4 kW or between 9 and 11 kW, on a site exporting 7.5 kW with a hard export limit of 10 kW, gets

.. code-block:: json

    {"reference": -7.5,
     "curve": [[-13.5, 11], [-11.5, 9], [-9.9, 9], [-9.9, 7.4], [-3.9, 1.4], [-2.5, 1.4], [-2.5, 0]]}

It stays idle until 2.5 kW of extra sun brings the export to the limit, jumps to 1.4 kW there, follows the sun from 3.9 kW of it up to 7.4 kW,
jumps to 9 kW where 7.4 kW no longer keeps the export within the limit, and follows the sun again from 11.5 kW of it.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-charger-holes.png
    :width: 100%

    The charger's setpoint (left) never runs through one of its holes (shaded), and the connection (right) never crosses the export limit:
    each jump comes exactly where the current mode stops keeping the export within it.

For another example, take a slot in which the site imports 11.363 kW: 1.5 kW of base load, an EV that does not react charging at 11 kW,
and a battery discharging 1.137 kW of the 5 kW it could, so the reference is 12.5 kW.
Import costs 100 EUR/MWh in this hour and 101 EUR/MWh in the next, feed-in pays 10 EUR/MWh,
and a breach-priced import limit (``site-consumption-capacity``) stands at 12 kW.
The connection's cost bends at 0 kW, the price kink, and at 12 kW, the limit; in between, every kWh costs the import price.
So the battery gets

.. code-block:: json

    {"reference": 12.5,
     "curve": [[-17.5, 5], [-11.363, -1.137], [0.637, -1.137], [4.5, -5]]}

The client measures how far the base load deviates from its forecast:

- A rise of 2 kW lies 1.363 kW beyond the flat stretch, which ends where the site reaches the limit.
  The battery discharges ``-1.137 - 1.363 = -2.5`` kW,
  and the site imports ``11.363 + 2 - 1.363 = 12`` kW: at the limit, and no further.
- A rise of 0.5 kW lies within the flat stretch, so the battery keeps to its plan, and the site imports 11.863 kW.
  Absorbing it would only move the battery's energy from the dearer next hour into this one.
- A drop of 2 kW lies within the flat stretch too, far from the price kink, so the battery keeps to its plan, and the site imports 9.363 kW.


.. _reaction_groups:

Groups of devices
-----------------

Some devices share a capacity of their own, below the site's:
a battery and solar panels behind one hybrid inverter, or chargers on one feeder.
FlexMeasures plans each such group within its capacity, but devices reacting to the same surprise could together push the group past it,
even when the site as a whole has room.

The capacities of a group of devices the device belongs to (see :ref:`intermediate_power_constraints`) are not in the curve:
each group comes with the device's reaction object, under ``groups``, with its own reference and range, and the client keeps the group within them.

.. code-block:: json

    {
        "reference": 1.5,
        "curve": [[-6.0, 9.5], [4.0, -0.5]],
        "groups": [
            {"group": {"asset": 12}, "members": [{"sensor": 3}, {"sensor": 4}], "reference": 4.5, "range": [-10.5, 1.5]}
        ]
    }

The group is referenced as in the flex-model's ``group`` field, and its members by their power sensors, as sensor references.
The group's reference is its planned flow (here a charger planned at 4.5 kW and a battery at 0 kW behind a feeder with a ``power-capacity`` of 6 kW),
and its range the lowest and highest deviation of the group's flow from it that its limits allow (``null`` on a side without a limit):
its hard ``power-capacity``, and its breach-priced ``consumption-capacity`` and ``production-capacity`` where the plan keeps within them.
The client caps the device's setpoint so that the group's flow stays within ``reference + range``,
given what the group's other members (``members``, by power sensor) run at that moment: the setpoints of those before it in the order of the flex-model, and the power of the others.
A member the client does not control counts at its measured power, or at its plan where the client does not measure it.
An inflexible device joins a group through its own flex-model entry (see :ref:`inflexible_devices_in_flex_model`); it is then among the members, and its forecast counts in the group's reference.
A member of which only a share of its power counts towards the group comes with that ``share`` (see :ref:`reaction_group_shares`).
What the cap leaves of the deviation passes to the devices after it, like anything a device does not absorb;
so with a charger and a battery behind a feeder, and a PV panel outside it, extra sun the feeder cannot take is curtailed.
A device held from moving (by its own mode policy, say) leaves the group's room to the devices after it.

The curves and the range deal with different surprises.

- A deviation of the uncontrolled power (base load, sun): each member's own curve answers it.
- Where breaching a group's breach-priced limit pays for such a deviation: the group's curve says how far.
- A surprise of a flexible device (a car plugged in early, a battery found full, curtailable PV that is not curtailed): no curve covers it; the group's range is the fence it has to stay within.
- A hard limit gets no curve: it is never to be crossed.

A device's curve is a function of the deviation of the uncontrolled power (the base load and generation that FlexMeasures does not schedule), wherever on the site it occurs,
and says how the device answers that deviation.
The flexible devices can surprise too: a car plugged in early, a battery that turns out to be full, or a curtailable PV panel that is not curtailed and produces more than its plan, whose extra power the client steers into a charger.
Such a surprise is not on the curves' axis, so no curve accounts for it.
The range is what bounds it: it tells the client how far the group's flow may go, for whatever reason, without breaching a limit.
For example, take a feeder with a 6 kW limit, a battery behind it planned to charge 1.5 kW, and a charger behind it planned to idle, while the uncontrolled power is as forecast.
When a car arrives early and needs 3 kW, the range lets the charger take it while the battery keeps charging: a feeder flow of 4.5 kW.
Without the range, the client would only know the group's planned flow of 1.5 kW, and would have to make the car wait, or discharge the battery to make room, for a limit never at risk.
Where a breach-priced limit narrows the range, the group also gets a ``curve`` of how far the group's flow pays to deviate per deviation of the uncontrolled power,
as ``[deviation, group deviation]`` pairs (read like a device's curve).
A group with only a hard limit gets no curve: its range is all the client needs.
The client keeps the group within its range, widened as far as the curve goes at the deviation it sees:
the group gives way where breaching its limit costs less than what the connection would cost otherwise (an export the site cannot take, say), and holds elsewhere.
The curve never goes past the group's hard ``power-capacity``, so it holds all a client needs of it.
The curve counts each device's value of energy and the breach price, and walks the chain as the client does; it is exact, with a point wherever the chain has a kink, and a repeated deviation where it jumps.
Each member moves freely within the room the members before it leave, and past it where breaching pays to it, so the curve reaches what all members can take together, whatever their order.
How far a member goes past that room is worked out by a shortcut that is exact for devices whose cost grows ever steeper the further they move; for a device with a hole between its operation modes (a charger with a minimum power, say), it is so far checked on examples only.
For example, take a charger (idle, or charging between 1.4 and 7.4 kW) and a 10 kW battery, both empty, behind a feeder with a physical ``power-capacity`` of 100 kW and a breach-priced ``consumption-capacity`` of 6 kW,
at a site with a hard export limit of 10 kW and 2 kW of surplus sun, which the plan stores in the battery while the charger idles (the charger comes first in the flex-model).
The feeder then gets

.. code-block:: json

    {
        "group": {"asset": 12},
        "members": [{"sensor": 3}, {"sensor": 4}],
        "reference": 2.0,
        "range": [-102.0, 4.0],
        "curve": [[-60.8, 15.4], [-25.4, 15.4], [-14.0, 4.0], [-4.0, 4.0], [2.0, -2.0], [60.8, -2.0]]
    }

The range's low side is the 100 kW physical capacity, as the feeder has no breach-priced production capacity, and its high side the 6 kW breach-priced one, 4 kW above the plan.
The battery takes the first 4 kW of extra sun within that room, as storing it is worth more than exporting it.
The feeder then holds at 6 kW until the deviation passes −14 kW, beyond which the export limit would be breached otherwise,
and then gives way kW for kW, up to what its members can take together: 15.4 kW over its plan (the battery's remaining 8 kW and the charger's 7.4 kW), from −25.4 kW on.
Towards positive deviations, the curve only follows the battery charging less, within the range, so it changes nothing there.
The group curve widens the range only for a deviation of the uncontrolled power, as only that lies on its axis:
a surprise of a flexible device has to fit within the range as served, so for that, the client holds the group at a breach-priced limit, even where breaching it would pay.
Mostly, that only costs money (a car that arrives early waits, where breaching would pay).
But a curtailable PV panel that is not curtailed, inside or outside the group, is such a surprise too:
the client holds the group at its breach-priced limit rather than let its batteries take the extra sun, so the site can go past its hard export limit, by up to the surprise.
A client that counts a deviation it cannot control (a curtailable PV panel that is not curtailed, a battery found full) as uncontrolled power when it reads the curves would avoid this;
FlexMeasures may serve something for that later.
The group's ``range`` and ``curve`` come with the reaction object of each of its members, rather than with a schedule of the group itself:
a group referenced by its ``asset`` has no power sensor, so no schedule of its own, and the client caps each member by the group as it walks the chain,
so it finds what it needs with the device it is setting, in the one response it already reads for it.

.. _reaction_group_shares:

Devices in several groups
^^^^^^^^^^^^^^^^^^^^^^^^^^

A device may belong to several groups, each with a share of its power, such as the phases of a connection (see :ref:`several_groups`).
Its reaction object then holds each of these groups, and the device has to stay within the room of all of them.
A member that does not count in full comes with its ``share``, as a number between 0 and 1; a member without a ``share`` counts in full.

For example, take a three-phase battery (sensor 1) planned to charge 3 kW and a single-phase charger (sensor 3) planned to charge 2 kW on the first phase, on a connection with 5.75 kW per phase.
The battery's groups are then

.. code-block:: json

    [
        {"group": {"sensor": 11}, "members": [{"sensor": 1, "share": 0.3333333333333333}, {"sensor": 3}], "reference": 3.0, "range": [-8.75, 2.75]},
        {"group": {"sensor": 12}, "members": [{"sensor": 1, "share": 0.3333333333333333}], "reference": 1.0, "range": [-6.75, 4.75]},
        {"group": {"sensor": 13}, "members": [{"sensor": 1, "share": 0.3333333333333333}], "reference": 1.0, "range": [-6.75, 4.75]}
    ]

The reference and range are in the group's own flow, here the flow on one phase.
A member that deviates from its plan moves that flow by its share of the deviation,
so the room for a device in its own power is the group's range, less the shares of what the other members deviate, divided by the device's own share.
Here, the battery may charge up to 8.25 kW more while the charger keeps to its plan, limited by the first phase.
If the charger takes 1 kW more, the battery may charge up to 5.25 kW more.

.. warning::

    A client that does not read ``share`` counts each member in full.
    It then takes the battery to have a third of the room it has, and, worse, may count too much room when another member moves the other way:
    a battery that discharges 3 kW more makes 1 kW of room on each phase, not 3 kW.
    So use shares together with ``react`` only with a client that applies them.

    The `FlexMeasures client <https://github.com/FlexMeasures/flexmeasures-client>`_ applies them from v0.12.0.
    It names its version in the ``FlexMeasures-Client-Version`` header of each request, so FlexMeasures recognises older versions:
    a device with a ``share`` in its groups (its own, or that of another member) then gets a flat curve at its plan, without its groups, and the server logs a warning.
    The device follows its schedule, and the devices without shares in their groups still react.
    A request without that header is served the shares, so a client of your own has to apply them.

A reacting device in several groups takes groups with a ``power-capacity`` only; breach-priced limits are refused (see :ref:`several_groups`).


.. _reaction_new_schedule:

When to ask for a new schedule
------------------------------

Absorbing a deviation costs the device energy (or adds energy) that nothing in the rules makes up for, so its state of charge drifts from the plan;
so a controller that follows the rules must trigger a new schedule after absorbing:
once the state of charge has drifted by a set amount from the plan, and in any case before a target.
Likewise, when a deviation goes beyond the curve's ends (the band exit), trigger a new schedule.
Keep one request in flight at a time, whichever of the two reasons comes first.
Such a new schedule starts from the latest measurements, as FlexMeasures first refreshes the near term of the forecasts of the inflexible devices (see :ref:`scheduling_refresh_forecasts`).

A deviation beyond a curve's end that lasts only a moment, such as a kettle, is usually not worth a new schedule,
so a controller asks for one only once enough energy has gone past the curve's end, for long enough.
The picture below, from another example of the FlexMeasures client (``examples/reaction_rules_retrigger.py``), with scripted surprises and timings, shows this second by second.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-retrigger.png
    :width: 100%
    :alt: Panels over seven minutes: a kettle and an oven, the charger held at the end of its curve until a new plan comes with a curve that reaches further, what no device absorbed, the energy past the curve's end with the threshold at which a new schedule is requested, and the old and the new curve.

    A car that keeps energy for the morning can discharge only 1.5 kW more than planned.
    The kettle's two minutes past the end of the curve are not worth a new schedule; the oven, which stays on, is,
    and the new plan comes with a curve that covers it.


.. _reaction_not_protection:

What reaction rules are not
---------------------------

Reaction rules carry the economic intent of the plan; they are not a protection function.
They rest on forecasts, on a schedule that may be out of date, on the devices that opted in and their curves,
and on the controller's own measurements, timing and communication.
Keeping a connection, fuse or other physical limit within its rating remains the job of the installation's own protection,
which should work independently of FlexMeasures and of these rules.
A local load balancer, such as a charger's dynamic load balancing, holds a limit of its own by curtailing loads,
usually set with a margin below the physical rating or at a contracted capacity: in effect a soft limit, enforced locally.
Keep it in place; where its limit is also a site capacity in the flex-context, the plan avoids it, and the rules and the load balancer lean against the same limit.
What the load balancer curtails shows to the rules as a deviation from the plan (or from the forecast, for a load FlexMeasures does not schedule),
which lowers what the reacting devices are asked to absorb; so whichever of the two reacts first takes the rise.
A site capacity in the flex-context is a limit the plan respects and the rules lean against, not one FlexMeasures enforces.


Evaluating the rules in a controller
------------------------------------

The `FlexMeasures client <https://github.com/FlexMeasures/flexmeasures-client>`_ (v0.11.0 or later) evaluates the rules in its module ``flexmeasures_client.reaction``,
with pure functions, with no state and no I/O:
``curve_at`` reads a curve at a deviation, ``react`` gives a device's setpoint, ``residuals`` hands each device in the chain its residual,
``unabsorbed`` says what the last device leaves, and ``group_bounds`` and ``cap_to_bounds`` keep a group within its range.
Next to them, it offers the little state a live loop needs:
an exit gate and a drift gate that say when to ask for a new schedule, a smoother for the meter's noise, and a policy for switching between operation modes.
See its `scheduling guide <https://github.com/FlexMeasures/flexmeasures-client/blob/main/docs/scheduling.rst>`_ for how to use them.
