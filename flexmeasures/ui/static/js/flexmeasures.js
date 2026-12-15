$(document).ready(function () {
    ready();
});

$(window).resize(function () {
    $('body').css('padding-top', $("#navbar-fixed-top").height());
    $('.floatThead-container').css('top', $("#navbar-container").height() - $('#topnavbar').height());
    $('.floatThead-container').css('margin-top', $("#navbar-container").height() - $('#topnavbar').height());
});


$(window).scroll(function () {
    $('.floatThead-container').css('top', $("#navbar-container").height() - $('#topnavbar').height());
});


var offshoreOrdered = false;
var batteryOrdered = false;


/**
 * Escape text for use in HTML, as element content or as a quoted attribute value.
 *
 * For the inline scripts of pages that build table cells as HTML (DataTables inserts cell data as HTML):
 * names, emails and other strings users typed must go through this.
 * Modules can import the same function from ui-utils.js.
 */
function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#39;");
}

function showMsg(msg) {
    $("#msgModal .modal-content").html(msg);
    $("#msgModal").modal("show");
}


function clickableTable(element, urlColumn) {
    // This will keep actions like text selection or dragging functional
    var table = $(element).DataTable();
    var tbody = element.getElementsByTagName('tbody')[0];
    var startX, startY;
    var radiusLimit = 0;  // how much the mouse is allowed to move during clicking

    $(tbody).on({
        mousedown: function (event) {
            startX = event.pageX;
            startY = event.pageY;
        },
        mouseup: function (event) {
            var endX = event.pageX;
            var endY = event.pageY;

            var deltaX = endX - startX;
            var deltaY = endY - startY;

            var euclidean = Math.sqrt(deltaX * deltaX + deltaY * deltaY);

            if (euclidean <= radiusLimit) {
                var columnIndex = table.column(':contains(' + urlColumn + ')').index();
                
                var data = table.row(this).data();
                if(Array.isArray(data)){
                    var url = data[columnIndex];
                } else{
                    var url = data["url"];
                }
                handleClick(event, url);
            }
        }
    }, 'tr');
}


function handleClick(event, url) {
    // ignore clicks on (or inside) links, buttons and form controls, which act on their own
    if (event.target.closest('a, button, input, select, label')) {
        return
    } else if (event.ctrlKey) {
        window.open(url, "_blank");
    } else {
        window.open(url, "_self");
    }
}


/**
 * Set the defaults of every DataTables table, and give each the table look (see .fm-table in flexmeasures.css).
 * base.html calls this right after loading DataTables, so tables a page builds before this script's ready() get them too.
 */
function setDataTablesDefaults() {
    $.extend(true, $.fn.dataTable.defaults, {
        "conditionalPaging": {
            style: 'fade',
            speed: 2000,
        },
        "searching": true,
        "ordering": true,
        "info": true,
        "order": [],
        "lengthMenu": [[5, 10, 25, 50, 100, -1], [5, 10, 25, 50, 100, "All"]],
        "pageLength": 10,  // initial page length
        // The search box above the table, then the table, then a footer with the page length, the record range and the pages,
        // as in the listings of organisations, assets and users (see listing-table.js).
        "dom": '<"fm-table-toolbar"f>rt<"fm-listing-footer"<"fm-listing-length"l><"fm-listing-info"i><"fm-listing-pages"p>>',
        "language": {
            "lengthMenu": "Rows per page _MENU_",
            "search": "",
            "searchPlaceholder": "Search",
            "info": "_START_–_END_ of _TOTAL_",
            "infoFiltered": "(of _MAX_)",
            "infoEmpty": "",
            "zeroRecords": "Nothing matches your search",
            "emptyTable": "Nothing to show yet",
            "paginate": {"previous": "‹", "next": "›"},
        },
        "columnDefs": [{
            "targets": 'no-sort',
            "orderable": false,
        }],
        "stateSave": true,
    });
    // Every DataTables table gets the table look (see .fm-table in flexmeasures.css), also those built later on.
    $(document).on('preInit.dt', function (event, settings) {
        $(settings.nTable).addClass('fm-table');
    });
}


function ready() {

    console.log("ready...");


    // For custom hover effects that linger for some time

    $("i").hover(
        function () {
            $(this).addClass('over');
        },
        function () {
            $(this).delay(3000).queue(function (next) {
                $(this).removeClass('over');
                next();
            });
        }
    );

    // Table pagination (the defaults are set by setDataTablesDefaults, once DataTables has loaded)

    // just searching and ordering, no paging
    $('.paginate-without-paging').DataTable({
        "paging": false,
    });
    // searching, ordering and paging
    $('.paginate').DataTable();
    // set default page lengths
    $('.paginate-5').dataTable().api().page.len(5).draw();
    $('.paginate-10').dataTable().api().page.len(10).draw();

    // Tables with the nav-on-click class

    navTables = document.getElementsByClassName('nav-on-click');
    Array.prototype.forEach.call(navTables, function(t) {clickableTable(t, 'URL')});


    // Navbar behaviour

    $(document.body).css('padding-top', $('#topnavbar').height());
    $(window).resize(function () {
        $(document.body).css('padding-top', $('#topnavbar').height());
    });


    // Table behaviour

    // Skip DataTables-managed tables: floatThead's cloned header intercepts
    // pointer events over the real (DataTables-bound) header cells, making
    // sort clicks fail silently. DataTables tables get the "dataTable" class
    // synchronously on init, and their own scripts run before this one.
    // Nor tables with the table look, whose headers it styles; these tables are short.
    $('table').not('.dataTable').not('.fm-table').floatThead({
        position: 'absolute',
        top: $('#topnavbar').height(),
        scrollContainer: true
    });


    // activate tooltips
    $('[data-toggle="tooltip"]').tooltip();
}

const numberWithCommas = (x) => {
    var parts = x.toString().split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return parts.join(".");
}


/** Tooltips: Register custom formatters */

/* Quantities incl. units
 * Usage:
 *     {
 *         'format': [<d3-format>, <sensor unit>, <optional preference to show currency symbol instead of currency code>],
 *         'formatType': 'quantityWithUnitFormat'
 *     }
 * The use of currency symbols, such as the euro sign (€), should be reserved for use in graphics.
 * See, for example, https://publications.europa.eu/code/en/en-370303.htm
 * The rationale behind this is that they are often ambiguous.
 * For example, both the Australian dollar (AUD) and the United States dollar (USD) map to the dollar sign ($).
 */
vega.expressionFunction('quantityWithUnitFormat', function(datum, params) {
    const formatDef = {
        "decimal": ".",
        "thousands": " ",
        "grouping": [3],
    };
    const locale = d3.formatLocale(formatDef);
    //  The third element on param allows choosing to show the currency symbol (true) or the currency name (false)
    if (params.length > 2 && params[2] === true){
        return locale.format(params[0])(datum) + " " + convertCurrencyCodeToSymbol(params[1]);
    }
    else {
        return locale.format(params[0])(datum) + " " + params[1];
    }
});

/*
 * Timedeltas measured in human-readable quantities (usually not milliseconds)
 * Usage:
 *     {
 *         'format': [<d3-format>, <breakpoint>],
 *         'formatType': 'timedeltaFormat'
 *     }
 * <d3-format>  is a d3 format identifier, e.g. 'd' for decimal notation, rounded to integer.
 *              See https://github.com/d3/d3-format for more details.
 * <breakpoint> is a scalar that decides the breakpoint from one duration unit to the next larger unit.
 *              For example, a breakpoint of 4 means we format 4 days as '4 days', but 3.96 days as '95 hours'.
 */
vega.expressionFunction('timedeltaFormat', function(timedelta, params) {
    return (Math.abs(timedelta) > 1000 * 60 * 60 * 24 * 365.2425 * params[1] ? d3.format(params[0])(timedelta / (1000 * 60 * 60 * 24 * 365.2425)) + " years"
        : Math.abs(timedelta) > 1000 * 60 * 60 * 24 * params[1] ? d3.format(params[0])(timedelta / (1000 * 60 * 60 * 24)) + " days"
        : Math.abs(timedelta) > 1000 * 60 * 60 * params[1] ? d3.format(params[0])(timedelta / (1000 * 60 * 60)) + " hours"
        : Math.abs(timedelta) > 1000 * 60 * params[1] ? d3.format(params[0])(timedelta / (1000 * 60)) + " minutes"
        : Math.abs(timedelta) > 1000 * params[1] ? d3.format(params[0])(timedelta / 1000) + " seconds"
        : d3.format(params[0])(timedelta) + " milliseconds");
});

/*
 * Timezone offset including IANA timezone name
 * Usage:
 *     {
 *         'format': [<IANA timezone name, e.g. 'Europe/Amsterdam'>],
 *         'formatType': 'timezoneFormat'
 *     }
 */
vega.expressionFunction('timezoneFormat', function(date, params) {
    const timezoneString = params[0];
    const tzOffsetNumber = date.getTimezoneOffset();
    const tzDate = new Date(0,0,0,0,Math.abs(tzOffsetNumber));
    return `${ tzOffsetNumber > 0 ? '-' : '+'}${("" + tzDate.getHours()).padStart(2, '0')}:${("" + tzDate.getMinutes()).padStart(2, '0')}` + ' (' + timezoneString + ')';
});

/*
 * Convert any currency codes in the unit to currency symbols.
 * This relies on the currencyToSymbolMap imported from currency-symbol-map/map.js
 */
const convertCurrencyCodeToSymbol = (unit) => {
    return replaceMultiple(unit, currencySymbolMap);
};

/**
 * Replaces multiple substrings in a given string based on a provided mapping object.
 *
 * @param {string} str - The input string in which replacements will be performed.
 * @param {Object} mapObj - An object where keys are substrings to be replaced, and values are their corresponding replacements.
 * @returns {string} - A new string with the specified substitutions applied.
 *
 * @example
 * // Replace currency codes with symbols in the given string
 * const inputString = "The price is 50 EUR/MWh, and 30 AUD/MWh.";
 * const currencyMapping = { EUR: '€', AUD: '$' };
 * const result = replace_multiple(inputString, currencyMapping);
 * // The result will be "The price is 50 €/MWh, and 30 $/MWh."
 */
function replaceMultiple(str, mapObj){
    // Create a regular expression pattern using the keys of the mapObj joined with "|" (OR) to match any of the substrings.
    let regex = new RegExp(Object.keys(mapObj).join("|"),"g");
    // Use the regular expression to replace matched substrings with their corresponding values from the mapObj.
    // The "g" flag makes the replacement global (replaces all occurrences), and it is case-sensitive by default.
    return str.replace(regex, matched => mapObj[matched]);
}


function getTimeAgo(timestamp) {
    /**
     * Converts a timestamp into a human-readable "time ago" format.
     *
     * @param {number} timestamp - The timestamp in milliseconds to convert.
     * @returns {string} A string representing how much time has passed since the given timestamp,
     *                   formatted as "X seconds ago", "X minutes ago", "X hours ago", or "X days ago".
     */
    const now = Date.now();
    const diffInSeconds = Math.floor((now - timestamp) / 1000); // Difference in seconds
    if (diffInSeconds < 60) {
        return `${diffInSeconds} seconds ago`;
    } else if (diffInSeconds < 3600) {
        const minutes = Math.floor(diffInSeconds / 60);
        return `${minutes} minute${minutes > 1 ? 's' : ''} ago`;
    } else if (diffInSeconds < 86400) {
        const hours = Math.floor(diffInSeconds / 3600);
        return `${hours} hour${hours > 1 ? 's' : ''} ago`;
    } else {
        const days = Math.floor(diffInSeconds / 86400);
        return `${days} day${days > 1 ? 's' : ''} ago`;
    }
}

// Renders a date in the local timezone, including day of the week.
// e.g. "Fri, 22 May 2020"
const dateFormatter = new Intl.DateTimeFormat(
  [], {"year": "numeric", "month": "long", "day": "numeric"}
)

// Renders a compact date in the local timezone without a time component.
const shortDateFormatter = new Intl.DateTimeFormat(
    [], {"year": "numeric", "month": "short", "day": "2-digit"}
)

// Renders an HH:MM time in the local timezone, including timezone info.
// e.g. "12:17 BST"
const timeFormatter = new Intl.DateTimeFormat(
  [], {"hour": "numeric", "minute": "numeric", "timeZoneName": "short"}
)

/** Given an ISO 8601 date string, render it as a more friendly date
 *  in the user's timezone.
 * 
 *  Examples:
 *  - "today @ 12:00 BST"
 *  - "yesterday @ 11:00 CST"
 *  - "Fri, 22 May 2020 @ 10:00 PST"
 */
function getHumanFriendlyDateString(iso8601_date_string) {
  const date = new Date(Date.parse(iso8601_date_string));

  // When are today and yesterday?
  const today = new Date();
  const yesterday = new Date().setDate(today.getDate() - 1);

  // We have to compare the *formatted* dates rather than the actual dates --
  // for example, if the UTC date and the localised date fall on either side
  // of midnight.
  if (dateFormatter.format(date) == dateFormatter.format(today)) {
    return "today @ " + timeFormatter.format(date);
  } else if (dateFormatter.format(date) == dateFormatter.format(yesterday)) {
    return "yesterday @ " + timeFormatter.format(date);
  } else {
    return dateFormatter.format(date) + " @ " + timeFormatter.format(date);
  }
}

/** Given an ISO 8601 date string, render a human-friendly description
 *  of how far off it is, if it is near.
 *
 *  Examples:
 *  - "just now"
 *  - "10 seconds ago"
 *  - "20 minutes ago"
 *  - "in 6 minutes"
 *  - "tomorrow"
 * 
 * If further off than 7 days, let getHumanFriendlyDateString take over,
 * or use options.fallback, for a caller that knows a better absolute rendering than the viewer's own clock.
 */
function getHumanFriendlyDeltaOrTimeStr(iso8601_date_string, options = {}) {
    const dateOnlyForOlder = options.dateOnlyForOlder === true;
  const date = new Date(Date.parse(iso8601_date_string));
  const now = new Date();

  // The raw difference in milliseconds (negative if 'date' is in the future)
  const deltaMilliseconds = now - date;

  // Determine if the date is in the future or past (negative means future and positive means past)
  const isFuture = deltaMilliseconds < 0;
  // A future moment reads as "in 6 minutes", the way people say it, while a past one keeps the "6 minutes ago" form.
  const relative = (amount, unit) => isFuture ? `in ${amount} ${unit}` : `${amount} ${unit} ago`;

  // Use the absolute value for all time unit calculations
  const absDeltaMilliseconds = Math.abs(deltaMilliseconds);

  const deltaSeconds = Math.floor(absDeltaMilliseconds / 1000);
  const deltaMinutes = Math.floor(deltaSeconds / 60);
  const deltaHours = Math.floor(deltaMinutes / 60);
  const deltaDays = Math.floor(deltaHours / 24);

  // --- Logic for Seconds and Minutes ---

  if (deltaSeconds < 5) {
    return "just now";
  } else if (deltaSeconds < 60) {
    return relative(deltaSeconds, "seconds");
  } else if (deltaMinutes === 1) {
    return relative(1, "minute");
  } else if (deltaMinutes < 60) {
    return relative(deltaMinutes, "minutes");
  }

  // --- Logic for Hours ---
  else if (deltaHours === 1) {
    return relative(1, "hour");
  } else if (deltaHours < 24) {
    return relative(deltaHours, "hours");
  }

  // --- Logic for Days (24+ hours) ---

  // 1. Handle Tomorrow/Yesterday
  else if (deltaDays === 1) {
    if (isFuture) {
      return "tomorrow";
    } else {
      return "yesterday";
    }
  }

  // 2. Handle Up to 7 Days (e.g., "in 3 days" or "3 days ago")
  else if (deltaDays < 7) {
    if (isFuture) {
      return "in " + deltaDays + " days";
    } else {
      return deltaDays + " days ago";
    }
  }

  // 3. Fallback: Too far in the past or future
  else {
        // A caller whose moment belongs to another clock than the viewer's can render it itself.
        if (options.fallback !== undefined) {
            return options.fallback;
        }

        // For table views, optionally hide time for older moments.
        if (dateOnlyForOlder) {
            return shortDateFormatter.format(date);
        }

        // If the difference is 7 days or more, return the full date string.
        return getHumanFriendlyDateString(iso8601_date_string);
  }
}

function humanizeIsoDuration(isoDuration) {
  if (typeof isoDuration !== "string") {
    return isoDuration;
  }

  const match = isoDuration.match(
    /^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/,
  );

  if (!match) {
    return isoDuration;
  }

  const units = [
    { value: match[1], label: "year" },
    { value: match[2], label: "month" },
    { value: match[3], label: "week" },
    { value: match[4], label: "day" },
    { value: match[5], label: "hour" },
    { value: match[6], label: "minute" },
    { value: match[7], label: "second" },
  ];

  const parts = units
    .filter((unit) => unit.value !== undefined)
    .map((unit) => {
      const num = Number(unit.value);
      const suffix = num === 1 ? "" : "s";
      return `${unit.value} ${unit.label}${suffix}`;
    });

  return parts.length > 0 ? parts.join(" ") : isoDuration;
}

// Function to return a loading row for a table
function getLoadingRow(id="loading-row") {
    const loading_row = `
        <tr id="${id}">
            <td colspan="5" class="text-center">
                <i class="fa fa-spinner fa-spin"></i> Loading...
            </td>
        </tr>
    `;
    return loading_row;
}

function unpackData(data) {
    return Object.fromEntries(
        Object.entries(data).map(([key, value]) => {
            if (Array.isArray(value) && value.every(item => Array.isArray(item) && item.length === 2)) {
                return [key, Object.fromEntries(value)];
            }
            console.error(`Invalid entry for key: ${key}`, value);
            return [key, value];
        })
    );
}

// The key under which the stats endpoint reports the statistics covering every source.
// Kept in step with ALL_SOURCES_KEY in flexmeasures/data/services/sensors.py.
const ALL_SOURCES_KEY = "All sources";

function getLatestBeliefName(data) {
    return Object.keys(data).reduce((latest, name) => {
        const currentBeliefTime = new Date(data[name]["Last recorded"]);
        const latestBeliefTime = latest ? new Date(data[latest]["Last recorded"]) : new Date(0);
        return currentBeliefTime > latestBeliefTime ? name : latest;
    }, null);
}

function updateStatsTable(stats, tableBody) {
    tableBody.innerHTML = ''; // Clear the table body

    Object.entries(stats).forEach(([key, val]) => {
        const row = document.createElement('tr');
        const keyCell = document.createElement('th');
        var valueTitle = "";
        const valueCell = document.createElement('td');

        keyCell.textContent = key;
        // Round value to 2 decimal points if it's a number
        if (typeof val === 'number' & key != 'Number of values') {
            valueCell.textContent = val.toFixed(4);
        } else if (typeof val === 'string' & (key.includes("First") | key.includes("Last"))) {
            valueCell.textContent = getHumanFriendlyDeltaOrTimeStr(val);
            valueTitle = val;
        } else {
            valueCell.textContent = val;
        }

        if (valueTitle !== ""){
            valueCell.setAttribute("title", valueTitle);
        }
        row.appendChild(keyCell);
        row.appendChild(valueCell);
        tableBody.appendChild(row);
    });
}

function sourceIdFromKey(sourceKey) {
    // Source keys are shown as "<description> (ID: <id>)"
    const idMatch = String(sourceKey).match(/\(ID:\s*(\d+)\)$/);
    return idMatch ? idMatch[1] : null;
}

function preselectedSourceId() {
    // The sensor page passes on the source query parameter, if given
    const preselected = document.getElementById('sensorPageData')?.dataset.preselectedSourceId;
    return preselected ? String(preselected) : null;
}

function setUpSourceDetailsButton(sourceKey) {
    // Let the button next to the source selector show the details of the selected source
    const detailsButton = document.getElementById('sourceDetailsButton');
    if (!detailsButton) { return; }
    const sourceId = sourceIdFromKey(sourceKey);
    if (!sourceId) {
        detailsButton.classList.add('d-none');
        return;
    }
    detailsButton.classList.remove('d-none');
    detailsButton.dataset.sourceId = sourceId;
}

function showSourceDetails(sourceId) {
    const title = document.getElementById('SourceDetailsTitle');
    const body = document.getElementById('SourceDetailsBody');
    if (!body) { return; }
    title.textContent = `Data source ${sourceId}`;
    body.textContent = 'Loading ...';
    fetch(`/api/v3_0/sources/${encodeURIComponent(sourceId)}`)
    .then(response => {
        if (!response.ok) { throw new Error(`status ${response.status}`); }
        return response.json();
    })
    .then(source => {
        title.textContent = `Data source ${source.id}: ${source.description}`;
        const table = document.createElement('table');
        table.className = 'table table-striped';
        Object.entries(source).forEach(([field, value]) => {
            const row = document.createElement('tr');
            const fieldCell = document.createElement('th');
            fieldCell.textContent = field;
            const valueCell = document.createElement('td');
            if (value !== null && typeof value === 'object') {
                const pre = document.createElement('pre');
                pre.className = 'mb-0';
                pre.textContent = JSON.stringify(value, null, 4);
                valueCell.appendChild(pre);
            } else {
                valueCell.textContent = value === null ? '—' : String(value);
            }
            row.appendChild(fieldCell);
            row.appendChild(valueCell);
            table.appendChild(row);
        });
        body.innerHTML = '';
        body.appendChild(table);
    })
    .catch(error => {
        body.textContent = `Could not load the details of this data source (${error.message}).`;
    });
}

function loadSensorStats(sensor_id, event_start_time="", event_end_time="", fresh=false) {
    const spinner = document.getElementById('spinner-run-simulation');
    const dropdownContainer = document.getElementById('sourceKeyDropdownContainer');
    const tableBody = document.getElementById('statsTableBody');
    const toggleStatsCheckbox = document.getElementById('toggleStatsCheckbox');
    const dropdownMenu = document.getElementById('sourceKeyDropdownMenu');
    const dropdownButton = document.getElementById('sourceKeyDropdown');
    const noDataWarning = document.getElementById('noDataWarning');
    const fetchError = document.getElementById('fetchError');
    const allTimeStatsWarning = document.getElementById('allTimeStatsWarning');
    let queryParams = '?sort=false';
    // Show the spinner
    spinner.classList.remove('d-none');
    if (toggleStatsCheckbox.checked) {
        queryParams = `?sort=false&event_start_time=${event_start_time}&event_end_time=${event_end_time}`
    }
    //add a cache buster to ensure we get the latest data after an upload
    if (fresh === true) {
        queryParams += `&fresh=true`;
    }

    // Enable all the default behaviors on every API call.
    dropdownMenu.innerHTML = '';
    noDataWarning.classList.add('d-none');
    fetchError.classList.add('d-none');
    // Show all-time warning when the checkbox is unchecked (showing all-time stats)
    if (allTimeStatsWarning) {
        if (!toggleStatsCheckbox.checked) {
            allTimeStatsWarning.classList.remove('d-none');
        } else {
            allTimeStatsWarning.classList.add('d-none');
        }
    }
    tableBody.innerHTML = '';
    
    fetch('/api/v3_0/sensors/' + sensor_id + '/stats' + queryParams)
    .then(response => response.json())
    .then(data => {
        // Remove 'status' sourceKey
        delete data['status'];
        data = unpackData(data);

        // Preset forecastStart to latest "Last event end"
        presetForecastStartToLatest(data);

        if (Object.keys(data).length > 0) {
            // Show the header and dropdown container
            dropdownContainer.classList.remove('d-none');
            // Populate the dropdown menu with sourceKeys, the combined entry first.
            // The response arrives with its keys sorted, which does not put it there.
            const sourceKeys = Object.keys(data);
            if (sourceKeys.includes(ALL_SOURCES_KEY)) {
                sourceKeys.splice(sourceKeys.indexOf(ALL_SOURCES_KEY), 1);
                sourceKeys.unshift(ALL_SOURCES_KEY);
            }
            sourceKeys.forEach(sourceKey => {
                const dropdownItem = document.createElement('li');
                const dropdownLink = document.createElement('a');
                dropdownLink.className = 'dropdown-item';
                dropdownLink.href = '#';
                dropdownLink.textContent = sourceKey;
                dropdownLink.dataset.sourceKey = sourceKey;

                dropdownLink.addEventListener('click', function(event) {
                    event.preventDefault();
                    const selectedSourceKey = event.target.dataset.sourceKey;
                    dropdownButton.textContent = selectedSourceKey;
                    updateStatsTable(data[selectedSourceKey], tableBody);
                    setUpSourceDetailsButton(selectedSourceKey);
                });

                dropdownItem.appendChild(dropdownLink);
                dropdownMenu.appendChild(dropdownItem);
            });

            // Show the source pre-selected via the source query parameter (e.g. when
            // arriving here from an automation), or else every source at once, as the graph does.
            // A sensor recorded by a single source gets no combined entry, so fall back to that source.
            const preselectedSourceKey = Object.keys(data).find(
                sourceKey => sourceIdFromKey(sourceKey) === preselectedSourceId()
            );
            const firstSourceKey = preselectedSourceKey
                || (ALL_SOURCES_KEY in data ? ALL_SOURCES_KEY : getLatestBeliefName(data));
            dropdownButton.textContent = firstSourceKey;
            updateStatsTable(data[firstSourceKey], tableBody);
            setUpSourceDetailsButton(firstSourceKey);

            // Populate the "Delete data" source dropdown if it exists on the page,
            // re-using the stats data already fetched to avoid a duplicate API call.
            const deleteSourceSelect = document.getElementById('deleteDataSource');
            if (deleteSourceSelect) {
                // Keep only the "All sources" placeholder option, then add sources from stats
                deleteSourceSelect.innerHTML = '<option value="">All sources</option>';
                Object.keys(data).forEach(sourceKey => {
                    const idMatch = sourceKey.match(/\(ID:\s*(\d+)\)$/);
                    if (!idMatch) { return; }
                    const option = document.createElement('option');
                    option.value = idMatch[1];
                    option.textContent = sourceKey;
                    deleteSourceSelect.appendChild(option);
                });
            }

            // Notify the "Delete data" panel only when the stats cover all sensor data.
            // The selected-duration stats should not redefine "all sensor data".
            const firstEventDates = Object.values(data)
                .map(d => new Date(d["First event start"]))
                .filter(d => !isNaN(d.getTime()));
            const lastEventDates = Object.values(data)
                .map(d => new Date(d["Last event end"]))
                .filter(d => !isNaN(d.getTime()));
            if (
                !toggleStatsCheckbox.checked
                && firstEventDates.length > 0
                && lastEventDates.length > 0
            ) {
                document.dispatchEvent(new CustomEvent('sensorDataRangeAvailable', {
                    detail: {
                        firstEventStart: new Date(Math.min(...firstEventDates)),
                        lastEventEnd: new Date(Math.max(...lastEventDates))
                    }
                }));
            }
        } else {
            // If the stats table is empty, make the properties table full width
            noDataWarning.classList.remove('d-none');
            dropdownContainer.classList.add('d-none');
            tableBody.innerHTML = '';
            if (toggleStatsCheckbox.checked) {
                noDataWarning.innerHTML = 'There is no data for the selected date range.'
            }
        }
    })
    .catch(error => {
        console.error('Error:', error);
        dropdownContainer.classList.add('d-none');
        fetchError.textContent = 'There was a problem fetching statistics for this sensor\'s data: ' + error.message;
        fetchError.classList.remove('d-none');
    })
    .finally(() => {
        // Hide the spinner
        spinner.classList.add('d-none');
    });

}

function presetForecastStartToLatest(data) {
    const forecastStartInput = document.getElementById("forecastStart");
    if (!forecastStartInput) return; // panel not rendered (user has no permission)

    // Extract all "Last event end" values as Date objects
    const lastEventDates = Object.values(data)
        .map(d => new Date(d["Last event end"]))
        .filter(d => !isNaN(d)); // remove any invalid dates just in case

    if (lastEventDates.length === 0) return;

    // Find the latest date
    const latestDate = new Date(Math.max(...lastEventDates));

    // Format as yyyy-MM-ddTHH:mm for datetime-local input
    const pad = n => String(n).padStart(2, "0");
    const localDatetimeValue = `${latestDate.getFullYear()}-${pad(latestDate.getMonth()+1)}-${pad(latestDate.getDate())}T${pad(latestDate.getHours())}:${pad(latestDate.getMinutes())}`;

    // Set the input value
    forecastStartInput.value = localDatetimeValue;

    // If the forecast panel was in the "no data" state, switch it to the enabled state.
    // This handles the case where a user uploads data after the page has loaded.
    const forecastStartContainer = document.getElementById("forecastStartContainer");
    const forecastNoDataMessage = document.getElementById("forecastNoDataMessage");
    const triggerForecastButton = document.getElementById("triggerForecastButton");
    const forecastButtonDisabled = document.getElementById("forecastButtonDisabled");
    if (forecastStartContainer) forecastStartContainer.classList.remove("d-none");
    if (forecastNoDataMessage) forecastNoDataMessage.classList.add("d-none");
    if (triggerForecastButton) triggerForecastButton.classList.remove("d-none");
    if (forecastButtonDisabled) forecastButtonDisabled.classList.add("d-none");
}
