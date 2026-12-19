.. _annotations:

Annotations
===========

Annotations allow you to attach contextual information to accounts, assets, or sensors over specific time periods. 
They help document important events, holidays, alerts, maintenance windows, or any other information that adds context to your time series data.


What are annotations?
---------------------

An annotation is a piece of metadata associated with a specific entity (account, asset, or sensor) during a defined time period.
Each annotation includes:

- **Content**: Descriptive text (up to 1024 characters)
- **Time range**: Start and end times defining when the annotation applies
- **Type**: Category of the annotation (label, holiday, alert, warning, error, or feedback)
- **Prior**: Timestamp when the annotation was recorded
- **Source**: The data source that created the annotation (typically a user or automated system)


   .. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/annotations-on-graphs-example.png 
      :target: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/annotations-on-graphs-example.png
      :align: center
    
      An annotation displayed on the sensor page


Use cases
---------

Annotations are particularly useful for:

**Forecasting and Scheduling**
    Holiday annotations help forecasting algorithms understand when energy consumption patterns deviate from normal patterns.
    FlexMeasures can automatically import public holidays using ``flexmeasures add holidays`` (workalendar,
    default) or the ``holidays`` package (supports school holidays for selected countries).
    These can then be used directly as annotation regressors in the forecasting pipeline — see :ref:`forecasting`.

**Data Quality Tracking**
    Mark periods with known sensor issues, data gaps, or quality problems using ``error`` or ``warning`` type annotations.
    This helps analysts understand why certain data points might be unreliable.

**Operational Documentation**
    Document maintenance windows, system changes, or configuration updates with ``label`` type annotations.
    Record feedback about system behavior for future reference.

**Alert Management**
    Create ``alert`` type annotations for active issues requiring attention.
    When resolved, the status changes and the annotation becomes part of the operational history.

**Asset Context**
    Mark special events at the asset level (e.g., building renovations, equipment upgrades).
    These annotations appear in all related sensor charts for that asset.


Annotation types
----------------

FlexMeasures supports six annotation types:

``label``
    General-purpose annotations for documentation and notes. Default type if not specified.

``holiday``
    Public or organizational holidays that may affect energy patterns. Used by forecasting algorithms.

``alert``
    Active warnings requiring attention or action.

``warning``
    Informational warnings about potential issues or degraded conditions.

``error``
    Markers for periods with data quality issues, sensor failures, or system errors.

``feedback``
    User feedback or observations about system behavior or data.


Creating annotations via API
-----------------------------

The annotation API provides three POST endpoints:

- ``POST /api/v3_0/accounts/<id>/annotations`` - Annotate an account
- ``POST /api/v3_0/assets/<id>/annotations`` - Annotate an asset
- ``POST /api/v3_0/sensors/<id>/annotations`` - Annotate a sensor


**Authentication**

All annotation endpoints require authentication. Include your access token in the request header:

.. code-block:: json

    {
        "Authorization": "<your-access-token>"
    }

See :ref:`api_auth` for details on obtaining an access token.


**Permissions**

You need ``create-children`` permission on the target entity (account, asset, or sensor) to create annotations.
The permission system ensures users can only annotate resources they have access to.

See :ref:`authorization` for more details on FlexMeasures authorization.


**Request Format**

All annotation endpoints accept the same request body format:

.. code-block:: json

    {
        "content": "Sensor maintenance performed",
        "start": "2024-12-15T09:00:00+01:00",
        "end": "2024-12-15T11:00:00+01:00",
        "type": "label",
        "prior": "2024-12-15T08:45:00+01:00"
    }

**Required fields:**

- ``content`` (string): Description of the annotation. Maximum 1024 characters.
- ``start`` (ISO 8601 datetime): When the annotated period begins. Must include timezone.
- ``end`` (ISO 8601 datetime): When the annotated period ends. Must be after ``start``. Must include timezone.

**Optional fields:**

- ``type`` (string): One of ``"alert"``, ``"holiday"``, ``"label"``, ``"feedback"``, ``"warning"``, ``"error"``. Defaults to ``"label"``.
- ``prior`` (ISO 8601 datetime): When the annotation was recorded. Stays empty if omitted, so a re-post without a ``prior`` also matches on ``end`` (see below).

**Response Format**

Successful requests return the created annotation:

.. code-block:: json

    {
        "id": 123,
        "content": "Sensor maintenance performed",
        "start": "2024-12-15T09:00:00+01:00",
        "end": "2024-12-15T11:00:00+01:00",
        "type": "label",
        "prior": "2024-12-15T08:45:00+01:00",
        "source": 42
    }

The ``source`` identifies the data source that created the annotation (typically corresponds to the authenticated user).


**Status Codes**

- ``201 Created``: A new annotation was created
- ``200 OK``: An identical annotation already exists (idempotent behavior)
- ``400 Bad Request``: Invalid request data (e.g., end before start, missing required fields)
- ``401 Unauthorized``: Missing or invalid authentication token
- ``403 Forbidden``: User lacks permission to annotate this entity, or, when changing the end of an annotation, one of the entities it is linked to
- ``404 Not Found``: The specified account, asset, or sensor does not exist
- ``409 Conflict``: Changing the end of an existing annotation is not allowed on this server (see ``FLEXMEASURES_ALLOW_DATA_OVERWRITE``)
- ``422 Unprocessable Entity``: Request data fails validation
- ``500 Internal Server Error``: Server error during annotation creation


Examples
--------

**Example 1: Mark a holiday on an asset**

.. code-block:: bash

    curl -X POST "https://company.flexmeasures.io/api/v3_0/assets/5/annotations" \
      -H "Authorization: YOUR_TOKEN_HERE" \
      -H "Content-Type: application/json" \
      -d '{
        "content": "Christmas Day - reduced operations",
        "start": "2024-12-25T00:00:00+01:00",
        "end": "2024-12-26T00:00:00+01:00",
        "type": "holiday"
      }'

**Response:**

.. code-block:: json

    {
        "id": 456,
        "content": "Christmas Day - reduced operations",
        "start": "2024-12-25T00:00:00+01:00",
        "end": "2024-12-26T00:00:00+01:00",
        "type": "holiday",
        "prior": "2024-12-15T10:30:00+01:00",
        "source": 12
    }

**Status:** ``201 Created``


**Example 2: Document a sensor error**

.. code-block:: bash

    curl -X POST "https://company.flexmeasures.io/api/v3_0/sensors/42/annotations" \
      -H "Authorization: YOUR_TOKEN_HERE" \
      -H "Content-Type: application/json" \
      -d '{
        "content": "Temperature sensor malfunction - readings unreliable",
        "start": "2024-12-10T14:30:00+01:00",
        "end": "2024-12-10T16:45:00+01:00",
        "type": "error"
      }'

**Response:**

.. code-block:: json

    {
        "id": 457,
        "content": "Temperature sensor malfunction - readings unreliable",
        "start": "2024-12-10T14:30:00+01:00",
        "end": "2024-12-10T16:45:00+01:00",
        "type": "error",
        "prior": "2024-12-15T10:35:00+01:00",
        "source": 12
    }

**Status:** ``201 Created``


**Example 3: Python client example**

.. code-block:: python

    import requests
    from datetime import datetime, timezone, timedelta

    # Configuration
    FLEXMEASURES_URL = "https://company.flexmeasures.io"
    ACCESS_TOKEN = "your-access-token-here"
    
    # Create annotation for an account
    annotation_data = {
        "content": "Office closed for renovation",
        "start": "2025-01-15T00:00:00+01:00",
        "end": "2025-01-22T00:00:00+01:00",
        "type": "label"
    }
    
    response = requests.post(
        f"{FLEXMEASURES_URL}/api/v3_0/accounts/3/annotations",
        headers={
            "Authorization": ACCESS_TOKEN,
            "Content-Type": "application/json"
        },
        json=annotation_data
    )
    
    if response.status_code in (200, 201):
        annotation = response.json()
        print(f"Annotation created with ID: {annotation['id']}")
        if response.status_code == 200:
            print("(Annotation already existed)")
    else:
        print(f"Error: {response.status_code}")
        print(response.json())


**Example 4: Using Python helper function**

.. code-block:: python

    from datetime import datetime, timedelta, timezone
    import requests
    
    def create_annotation(entity_type, entity_id, content, start, end,
                         annotation_type="label", prior=None,
                         base_url="https://company.flexmeasures.io",
                         token=None):
        """Create an annotation via the FlexMeasures API.
        
        :param entity_type:     One of "accounts", "assets", "sensors"
        :param entity_id:       ID of the entity to annotate
        :param content:         Annotation text (max 1024 chars)
        :param start:           Start datetime (ISO 8601 string or datetime object)
        :param end:             End datetime (ISO 8601 string or datetime object)
        :param annotation_type: Type of annotation (default: "label")
        :param prior:           Optional recording time (ISO 8601 string or datetime object)
        :param base_url:        FlexMeasures instance URL
        :param token:           API access token
        :return:                Response JSON and status code tuple
        """
        # Convert datetime objects to ISO 8601 strings if needed
        if isinstance(start, datetime):
            start = start.isoformat()
        if isinstance(end, datetime):
            end = end.isoformat()
        if isinstance(prior, datetime):
            prior = prior.isoformat()
        
        url = f"{base_url}/api/v3_0/{entity_type}/{entity_id}/annotations"
        
        payload = {
            "content": content,
            "start": start,
            "end": end,
            "type": annotation_type
        }
        
        if prior:
            payload["prior"] = prior
        
        headers = {
            "Authorization": token,
            "Content-Type": "application/json"
        }
        
        response = requests.post(url, headers=headers, json=payload)
        return response.json(), response.status_code
    
    # Example usage
    now = datetime.now(timezone.utc)
    result, status = create_annotation(
        entity_type="sensors",
        entity_id=123,
        content="Scheduled maintenance",
        start=now + timedelta(hours=2),
        end=now + timedelta(hours=4),
        annotation_type="label",
        token="your-token-here"
    )
    
    print(f"Status: {status}")
    print(f"Annotation ID: {result.get('id')}")


Idempotency
-----------

The annotation API is idempotent. If you POST the same annotation data twice (same content, start time, recording time, source, and type),
the API will:

1. On first request: Create the annotation and return ``201 Created``
2. On subsequent identical requests: Return the existing annotation with ``200 OK``

This idempotency is based on a database uniqueness constraint on ``(content, start, prior, source, type)``.

**Why is this useful?**

- Safe to retry failed requests without creating duplicates
- Simplifies client code (no need to check if annotation exists first)
- Automated systems can safely re-run annotation creation scripts

The ``end`` field is not part of this identity.
If you post an existing annotation again with a ``prior`` and a different ``end``, that changes existing data,
so it is only allowed if the server allows overwriting data (``FLEXMEASURES_ALLOW_DATA_OVERWRITE``, off by default).
Then its end is updated and the API returns ``200 OK``; otherwise, the request is refused with ``409 Conflict`` and nothing changes.
Without a ``prior``, a different ``end`` creates a separate annotation.

**Annotations are shared events.**
Posting the same annotation to several sensors, assets or organisations links one annotation to all of them,
so updating its end through one of them changes it for all of them.
That is why changing its end needs permission to annotate every sensor, asset and organisation it is linked to;
otherwise, the request is refused with ``403 Forbidden`` and nothing changes.
The message names where else the annotation is shown, as far as you can see those sensors, assets and organisations.
For example, a public holiday shown on two sites is one event, and that is what you want.
If the events are separate, such as two batteries going offline in the same check but recovering at different times,
give them a distinct content, for example ``"Offline: battery A"`` and ``"Offline: battery B"``.


Creating annotations via CLI
-----------------------------

FlexMeasures provides CLI commands for creating annotations:

**General annotation command:**

.. code-block:: bash

    flexmeasures add annotation \
      --content "Maintenance window" \
      --start "2024-12-20T10:00:00+01:00" \
      --end "2024-12-20T12:00:00+01:00" \
      --type label \
      --account-id 1

You can target accounts, assets, or sensors:

.. code-block:: bash

    # Annotate a specific sensor
    flexmeasures add annotation --sensor-id 42 --content "..." --start "..." --end "..."
    
    # Annotate a specific asset
    flexmeasures add annotation --asset-id 5 --content "..." --start "..." --end "..."
    
    # Annotate an account
    flexmeasures add annotation --account-id 1 --content "..." --start "..." --end "..."


**Holiday import:**

The ``flexmeasures add holidays`` command supports both the `workalendar <https://github.com/workalendar/workalendar>`_ library (default) and the `holidays <https://python-holidays.readthedocs.io/>`_ package (for school holidays and additional subdivisions). Always pass ``--timezone`` matching the country's timezone so annotations are stored at local midnight rather than UTC midnight.

.. tip::

   Omitting ``--timezone`` uses the configured ``FLEXMEASURES_TIMEZONE``. If that
   setting is unavailable, FlexMeasures falls back to UTC.

.. tabs::

    .. tab:: workalendar (public holidays)

        Uses the `workalendar <https://github.com/workalendar/workalendar>`_ library. The default
        when no ``--subdiv`` or ``--category`` is specified.

        .. code-block:: bash

            # Add NL public holidays for 2025, stored at Amsterdam midnight
            flexmeasures add holidays --year 2025 --country NL --account 1 --timezone Europe/Amsterdam

            # Add German public holidays (federal level)
            flexmeasures add holidays --year 2025 --country DE --asset 5 --timezone Europe/Berlin

    .. tab:: workalendar (specific calendar class)

        Use ``--calendar-class`` to access a specific workalendar class not available via a plain
        country code, such as regional school holiday calendars.

        .. code-block:: bash

            # Netherlands school holidays for the "north" region in 2024
            flexmeasures add holidays --year 2024 \
              --calendar-class workalendar.europe.netherlands.NetherlandsWithSchoolHolidays \
              --calendar-kwargs '{"region": "north"}' \
              --account 1 --timezone Europe/Amsterdam

    .. tab:: holidays package (school holidays)

        Use ``--subdiv`` or ``--category school`` to automatically switch to the
        `holidays <https://python-holidays.readthedocs.io/>`_ package, which supports school
        holidays for selected countries.

        .. code-block:: bash

            # Bavaria school holidays for 2024
            flexmeasures add holidays --year 2024 --country DE --subdiv BY --category school \
              --account 1 --timezone Europe/Berlin

            # Dutch public holidays via the holidays package
            flexmeasures add holidays --year 2025 --country NL --package holidays \
              --account 1 --timezone Europe/Amsterdam

        Key options when using the holidays package:

        - ``--country``: ISO 3166-1 alpha-2 code (e.g. ``DE``, ``NL``, ``AT``).
        - ``--subdiv``: State/province code (e.g. ``BY`` for Bavaria).
        - ``--category``: ``public`` (default), ``school``, ``optional``. Check
          `python-holidays docs <https://python-holidays.readthedocs.io/>`_ for per-country options.

See ``flexmeasures add holidays --help`` for all options.


Viewing annotations
-------------------

**In the FlexMeasures UI:**

Annotations appear automatically in:

- **Sensor charts**: Individual sensor data views show all annotations linked to that sensor and its asset
- **Not yet in asset charts**: these might show all annotations linked to that asset, its parent assets, and its account

Annotations are displayed as vertical bands, with their text contents displayed on hover (select to keep it visible).

**Via API queries:**

When fetching sensor data through chart endpoints, you can control which annotations are included:

.. code-block:: bash

    GET /api/ui/sensor/42/chart?include_sensor_annotations=true&include_asset_annotations=true&include_account_annotations=true

This allows you to:

- Include only sensor-specific annotations
- Add broader context from asset and account annotations  
- Customize which annotation layers are visible

See :ref:`ui_support_api` for the documentation of the sensor chart endpoints.


Versions of an annotation
-------------------------

Annotations are versioned, as beliefs are.
An annotation is identified by its subject (the account, asset or sensor it is attached to), its source and its start.
Annotations sharing these are versions of one annotation, which may differ in their end, type and content,
and the most recent version is the one with the latest prior (or, among versions without one, the one recorded last).

The charts show only the most recent version of each annotation.
When replaying data, they show the most recent version as known at the replayed moment.
Searching annotations in code returns every version, unless ``most_recent_beliefs_only=True`` is passed to ``search_annotations``.

Note that two annotations without a prior that share their subject, source and start are versions of one annotation, too,
so only the one recorded last is shown on the charts.
For instance, the workalendar import of German holidays for 2008 gives Ascension Day and Labour Day both on May 1st.


Findings from data generators
-----------------------------

A data generator, such as a reporter checking sensors for gaps in their data, can return findings instead of data to record.
FlexMeasures saves each finding as a version of an annotation on the sensor it is about, with the finding's type saying how urgent it is
(for instance ``warning``, or ``alert`` when it requires action).
Each run saves a new version only of the findings that changed, and gives a finding it no longer returns a resolved version, of type ``label``.
With ``flexmeasures add report --dry-run``, the findings are printed instead.

See :ref:`reporting_findings` for how a reporter returns findings.


See also
--------

- :ref:`v3_0` - Complete API documentation including annotation endpoints
- :ref:`datamodel` - Overview of the FlexMeasures data model including annotations
- :ref:`cli` - Command-line interface documentation
- :ref:`authorization` - Authentication and authorization details
