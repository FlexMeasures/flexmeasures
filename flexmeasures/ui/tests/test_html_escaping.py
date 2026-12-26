"""Guard against text that users typed or uploaded being put into a page as HTML, where it could run a script (see GHSA-8jhg-vp9f-mqwh).

If the first test here fails on something you added, prefer to set it as text (`textContent`), or put it through `escapeHtml`.
Only if it can never hold text from outside our own code, or was escaped before, add it to REVIEWED, under the reason why.

The scanner reads our scripts without running them, so it has limits:
text that is built without any tag, and is only later handed to something that renders it as HTML, goes unnoticed, except in the cells of our tables.
"""

import re

import pytest

from flexmeasures.ui.tests.html_scanner import UI, scripts, unescaped_in_html

# What goes into HTML unescaped, and on how many lines, per file, grouped by why that is fine.
REVIEWED: list[dict[str, dict[str, int]]] = [
    # IDs, counts, positions and times, which are numbers or set by the server.
    {
        "static/js/audit-log.js": {"naturalDate": 1, "naturalDateTime": 1},
        "static/js/flexmeasures.js": {"id": 1},
        "static/js/ui-utils.js": {"sensor.id": 1, "sensorData.id": 1},
        "templates/accounts/account.html": {
            'account["id"]': 2,
            "active": 1,
            "getHumanFriendlyDeltaOrTimeStr(lastLogin, { dateOnlyForOlder: true })": 1,
            "getHumanFriendlyDeltaOrTimeStr(lastSeen, { dateOnlyForOlder: true })": 1,
            "id": 5,
            "latitude": 1,
            "longitude": 1,
            "sensors.length": 1,
        },
        "templates/accounts/accounts.html": {"assets": 1, "id": 2, "users": 1},
        "templates/assets/asset_automations.html": {
            "automation.active": 1,
            "automation.asset": 2,
            "automation.id": 8,
            "automationId": 1,
            "boxHeight": 1,
            "boxHeight / 2": 1,
            "boxWidth": 1,
            "boxWidth / 2": 1,
            "curve": 1,
            "height": 1,
            "id": 7,
            "index": 2,
            "runPlanStructure(plan)": 1,
            "sensor.id": 1,
            "source.id": 1,
            "width": 1,
            "x": 1,
            "y": 1,
        },
        "templates/assets/asset_context.html": {
            "String(fieldValue).charAt(0).toUpperCase()": 1,
            "String(fieldValue).slice(1)": 1,
        },
        "templates/assets/asset_graph.html": {"graphIndex": 2, "sensor.id": 4},
        "templates/assets/asset_new.html": {"asset.id": 2},
        "templates/assets/asset_properties.html": {
            "String(value).charAt(0).toUpperCase()": 2,
            "String(value).slice(1)": 2,
            "id": 2,
            "selectedIndex()": 2,
        },
        "templates/assets/assets.html": {
            "account['id']": 1,
            "id": 3,
            "latitude": 1,
            "longitude": 1,
            "sensors.length": 1,
        },
        "templates/includes/footer.html": {"CurrentYear": 1},
        "templates/includes/graphs.html": {"new Date(dataTime)": 1},
        "templates/sensors/sensor_new.html": {"sensorId": 1},
        "templates/sensors/status.html": {
            "createdAtTimestamp": 1,
            "getHumanFriendlyDeltaOrTimeStr(job.enqueued_at)": 1,
            "getHumanFriendlyDeltaOrTimeStr(sensor.staleness_since)": 1,
            "getTimeAgo(lastCallTime)": 1,
            "job.asset_id": 1,
            "job.enqueued_at": 1,
            "job.job_id": 1,
            "job.metadata_hash": 1,
            "jobId": 1,
            "lastCallTime": 1,
            "member.id": 1,
            "sensor.asset_id": 1,
            "sensor.id": 3,
            "sensor.staleness_since": 1,
            "sensorId": 1,
            "timeAgo": 1,
        },
        "templates/users/users.html": {
            'account["id"]': 1,
            "active": 1,
            "getHumanFriendlyDeltaOrTimeStr(lastLogin, { dateOnlyForOlder: true })": 1,
            "getHumanFriendlyDeltaOrTimeStr(lastSeen, { dateOnlyForOlder: true })": 1,
            "id": 1,
        },
    },
    # Fixed text of our own, or of our own schemas.
    {
        "static/js/draft-values.js": {"nextLabel": 1},
        "static/js/ui-utils.js": {"apiBasePath": 2},
        "templates/assets/asset_automations.html": {"scope": 1},
        "templates/assets/asset_context.html": {
            "description": 1,
            'exampleUnits.join(", ")': 1,
            "getFlexFieldTitle(contextKey)": 2,
            "getFlexFieldTitle(key)": 1,
            "headerText": 1,
            "key": 1,
            "spec.intro": 1,
        },
        "templates/assets/asset_graph.html": {"apiBasePath": 2},
        "templates/assets/asset_properties.html": {
            "getFlexFieldTitle(modelKey)": 1,
            "getFlexFieldTitle(name)": 3,
            "powerCapacityChildrenHint": 1,
            'schemaSpecs[modelKey]["description"]': 1,
            'schemaSpecs[modelKey]["example-units"].join(", ")': 1,
            'schemaSpecs[modelKey]["types"]["ui"]': 1,
            "storageEfficiencyWarning": 1,
        },
        "templates/includes/graphs.html": {"label": 1},
        "templates/includes/toasts.html": {
            "colorClass": 1,
            "colorStyle": 1,
            "title": 1,
        },
        "templates/sensors/status.html": {
            "jobStatusIcon": 1,
            "refreshIcon": 1,
            "statusIcon": 1,
        },
    },
    # Escaped where it is assigned, just before.
    {
        "templates/accounts/account.html": {"icon": 1},
        "templates/assets/asset_automations.html": {
            'details.join(" · ")': 1,
            "name": 1,
            "sourceParam": 1,
            "warning": 1,
        },
        "templates/assets/asset_graph.html": {"configField": 2},
        "templates/assets/asset_new.html": {"accountLabel": 2, "description": 2},
        "templates/assets/asset_properties.html": {"parentAssetNameEsc": 5},
        "templates/assets/assets.html": {"icon": 1},
        "templates/base.html": {"pendingToast": 1},
    },
    # HTML that our own code builds, whose parts are checked where it is built.
    {
        "static/js/fast-chart.js": {
            'rows .map( (r) => \'<tr><td style="color:#888;text-align:right;padding-right:12px;white-space:nowrap;">\' + escapeHtml(r[0]) + \'</td><td style="max-width:280px;white-space:normal;">\' + escapeHtml(r[1]) + "</td></tr>" ) .join("")': 1
        },
        "static/js/flexmeasures.js": {"msg": 1},
        "static/js/ui-utils.js": {"htmlString.trim()": 1},
        "templates/assets/asset_automations.html": {
            '[...rows, ...excludedRows].join("")': 1,
            "actionButtons(automation)": 1,
            'arrows.join("")': 1,
            "automationScopeOptions()": 3,
            "box": 2,
            'boxes.join("")': 1,
            "chainGraph(Number(automationId))": 1,
            "chainGraph(Number(this.dataset.automationId))": 1,
            'dependsOnText(res["depends-on"])': 1,
            "field": 1,
            "generatorConfig": 1,
            "help": 2,
            "label": 3,
            "manageItems": 1,
            "mark(id, running)": 1,
            "runItem": 1,
            "runWithDownstreamItem": 1,
            "runWithUpstreamItem": 1,
            "search": 1,
            'sensorLinks(res["input-sensors"], res.source)': 1,
            'sensorLinks(res["output-sensors"], res.source)': 1,
            "statusBadge(automation)": 1,
            'template.placeholders .map((placeholder, index) => templatePlaceholderHtml(placeholder, index, template)).join("")': 1,
            'warnings.join("")': 1,
        },
        "templates/assets/asset_context.html": {
            "flexContextFormEle.innerHTML.replace(document.getElementById(`${flexId}-control`).outerHTML, highlightedCard)": 1,
            "renderSelectInfoCards(selectedOption, description, exampleUnits)": 1,
        },
        "templates/assets/asset_new.html": {'badges.join("")': 3},
        "templates/assets/asset_properties.html": {
            "availableUnits.map(unit => '<option value=\"' + escapeHtml(unit) + '\">' + escapeHtml(unit) + '</option>').join('')": 1,
            'await renderSensor(value["sensor"])': 1,
            "groupParentHint": 1,
            "powerCapacityNote": 1,
            "sensor": 1,
            "useParentAsGroupButton": 1,
        },
        "templates/includes/toasts.html": {"message": 1},
        "templates/sensors/status.html": {
            "missingInfo": 1,
            'missingMembers.join(", ")': 1,
        },
    },
    # Settings of a request, or the fields of a form, rather than the cells of a table.
    {
        "templates/accounts/account.html": {"url": 2},
        "templates/accounts/accounts.html": {"url": 1},
        "templates/assets/asset_automations.html": {
            '$("#automationName").val()': 1,
            '$("#automationTemplate").val()': 1,
            '$("#automationTimezone").val()': 1,
            '$("#editAutomationName").val()': 1,
            '$("#editAutomationTimezone").val()': 1,
            "automation.timezone": 1,
            "copiedAutomationName(automation.name)": 1,
            "latestRun.id": 1,
        },
        "templates/assets/asset_properties.html": {"url": 1},
        "templates/assets/assets.html": {"url": 1},
        "templates/sensors/status.html": {
            "assetId": 2,
            "data.length": 1,
            "includeChildAssets": 1,
            "jobsQueue": 1,
            "page": 1,
            "sortBy": 1,
            "sortDir": 1,
        },
        "templates/users/users.html": {"url": 1},
    },
]


def test_nothing_unreviewed_goes_into_html_unescaped():
    """Whatever our templates and scripts put into HTML is escaped, or someone looked at why it need not be."""
    reviewed = {
        (path, expression): count
        for group in REVIEWED
        for path, expressions in group.items()
        for expression, count in expressions.items()
    }
    found: dict[tuple[str, str], list[int]] = {}
    for path, text in scripts():
        for line, expression in unescaped_in_html(text):
            found.setdefault((path, expression), []).append(line)
    unreviewed = [
        f"{path} puts this into HTML unescaped on lines {lines}, of which {reviewed.get((path, expression), 0)} reviewed: {expression}"
        for (path, expression), lines in found.items()
        if len(lines) > reviewed.get((path, expression), 0)
    ]
    assert not unreviewed, "\n".join(unreviewed)
    outdated = [
        f"{path}: {expression}"
        for (path, expression), count in reviewed.items()
        if len(found.get((path, expression), [])) < count
    ]
    assert (
        not outdated
    ), f"no longer as often in our code, so update REVIEWED: {outdated}"


@pytest.mark.parametrize(
    "script, expected",
    [
        ("body.innerHTML = message;", ["message"]),
        ("body.innerHTML += ok ? message : 'none';", ["message"]),
        ("body.insertAdjacentHTML('beforeend', message);", ["message"]),
        ("$('#body').html(message);", ["message"]),
        ("marker.bindPopup(asset.name);", ["asset.name"]),
        ("showToast(message, 'info', { html: true });", ["message"]),
        ("const row = `<b>${asset.name}</b>`;", ["asset.name"]),
        ("const row = '<b>' + asset.name + '</b>';", ["asset.name"]),
        (
            "const rows = `<ul>${names.length ? `<li>${name}</li>` : ''}</ul>`;",
            ["name"],
        ),
        ("f(`<b>${escapeHtml(a)}</b>`, x => `<i>${x.name}</i>`);", ["x.name"]),
        ("const row = `<b>${escapeHtml(name) + title}</b>`;", ["title"]),
        ("columns: [{ data: 'name' }]\nthis.name = name;", ["name"]),
        (
            "columns: [{ data: 'name' }]\nreturn {\n  name: asset.name,\n}",
            ["asset.name"],
        ),
        # Fine as they are
        ("columns: [{ data: 'name' }]\nthis.name = escapeHtml(name);", []),
        ("columns: [{ data: 'name', render: asText }]\nthis.name = name;", []),
        ("body.textContent = message;", []),
        ("showToast(message, 'info');", []),
        ("showToast(`${message} again`, 'info', { delay: 5 });", []),
        ("body.innerHTML = '<i>none</i>';", []),
        ("const row = `<b>${escapeHtml(asset.name)}</b>`;", []),
        ("const row = `<b>${n > 1 ? 'some' : Number(n)}</b>`;", []),
        ("const row = '<b>' + escapeHtml(asset.name) + '</b>';", []),
        ("const url = `/assets/${id}`;", []),
    ],
)
def test_scanner_notices_unescaped_text_in_html(script, expected):
    """The scanner notices each way our scripts put text into HTML, and leaves plain text and escaped text alone."""
    assert [expression for _, expression in unescaped_in_html(script)] == expected


def test_nothing_unreviewed_skips_the_escaping_by_jinja():
    """Jinja escapes what a template fills in, unless told that it is safe, which only our own data and what `tojson` gives are."""
    reviewed = {("includes/graphs.html", "chart_options")}
    found = {
        (str(path.relative_to(UI / "templates")), value.strip())
        for path in (UI / "templates").rglob("*.html")
        for value in re.findall(r"\{\{([^{}]*?)\|\s*safe\b", path.read_text())
        if not re.search(r"\|\s*tojson\s*$", value)
    }
    assert found <= reviewed, f"not escaped by Jinja: {sorted(found - reviewed)}"
