// Date range utils
export function subtract(oldDate, nDays) {
    var newDate = new Date(oldDate)
    newDate.setDate(newDate.getDate() - nDays);
    return newDate;
}
export function thisMonth(oldDate) {
    var d1 = new Date(oldDate)
    d1.setDate(1);
    var d2 = new Date(d1.getFullYear(), d1.getMonth() + 1, 0);
    return [d1, d2];
};
export function lastNMonths(oldDate, nMonths) {
    var d0 = new Date(oldDate)
    var d1 = new Date(d0.getFullYear(), d0.getMonth() - nMonths + 2, 0);
    d1.setDate(1);
    var d2 = new Date(d0.getFullYear(), d0.getMonth() + 1, 0);
    return [d1, d2];
};
export function getOffsetBetweenTimezonesForDate(date, timezone1, timezone2) {
    const o1 = getTimeZoneOffset(date, timezone1)
    const o2 = getTimeZoneOffset(date, timezone2)
    return o2 - o1
}

function getTimeZoneOffset(date, timeZone) {

    // Abuse the Intl API to get a local ISO 8601 string for a given time zone.
    let iso = date.toLocaleString('en-CA', { timeZone, hour12: false }).replace(', ', 'T');

    // Include the milliseconds from the original timestamp
    iso += '.' + date.getMilliseconds().toString().padStart(3, '0');

    // Lie to the Date object constructor that it's a UTC time.
    const lie = new Date(iso + 'Z');

    // Return the difference in timestamps, as minutes
    // Positive values are West of GMT, opposite of ISO 8601
    // this matches the output of `Date.getTimeZoneOffset`
    return -(lie - date) / 60 / 1000;
}

/**
 * Count the number of Daylight Saving Time (DST) transitions within a given datetime range.
 * @param {Date} startDate - The start date of the datetime range.
 * @param {Date} endDate - The end date of the datetime range.
 * @param {number} increment - The number of days to increment between iterations.
 * @returns {number} The count of DST transitions within the specified range.
 */
// Making a formatter takes much longer than using it, so keep one per timezone
const wallClockFormats = new Map();

/** Read the clock of a timezone at a given moment, as if it were UTC. Both are in milliseconds since the epoch. */
function toWallClock(ms, timeZone) {
    const parts = {};
    if (!wallClockFormats.has(timeZone)) {
        // hourCycle h23 writes midnight as 00:00, rather than as 24:00
        wallClockFormats.set(timeZone, new Intl.DateTimeFormat('en-US', {
            timeZone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric',
        }));
    }
    for (const { type, value } of wallClockFormats.get(timeZone).formatToParts(ms)) parts[type] = Number(value);
    return Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second) + (((ms % 1000) + 1000) % 1000);
}

/**
 * Add calendar months and days to a moment, on the calendar of a timezone.
 *
 * For example, adding a day to midnight gives the next midnight, also if the clock changes in between.
 *
 * @param {number} ms - The moment, in milliseconds since the epoch.
 * @param {{months: number, days: number, timezone: string}} calendar - What to add, and whose calendar to use.
 * @returns {number} The resulting moment, in milliseconds since the epoch.
 */
export function addCalendarUnits(ms, calendar) {
    return fromWallClock(toWallClock(ms, calendar.timezone), calendar, ms);
}

/** The moment at which the clock of a timezone shows the given time (as if it were UTC), after adding calendar months and days to that time. */
function fromWallClock(wallMs, { months = 0, days = 0, timezone }, near = wallMs) {
    const wall = new Date(wallMs);
    const dayOfMonth = wall.getUTCDate();
    wall.setUTCDate(1);
    wall.setUTCMonth(wall.getUTCMonth() + months);
    const lastDay = new Date(Date.UTC(wall.getUTCFullYear(), wall.getUTCMonth() + 1, 0)).getUTCDate();
    wall.setUTCDate(Math.min(dayOfMonth, lastDay) + days);
    // Go back from the clock to the moment, using the UTC offset that applies at that moment
    let result = near + (wall.getTime() - wallMs);
    for (let i = 0; i < 3; i++) result += wall.getTime() - toWallClock(result, timezone);
    return result;
}

/**
 * When the n-th event after the one that starts at `start` starts, so with n = 1, when that event ends.
 *
 * @param {number} start - The start of an event, in milliseconds since the epoch.
 * @param {number} n - How many events to move on.
 * @param {number} resolutionMs - How long each event lasts, in milliseconds.
 * @param {{months: number, days: number, timezone: string}|null} [calendar] - The calendar units each event lasts, if any.
 * @returns {number} The start of that event, in milliseconds since the epoch.
 */
export function eventStartAfter(start, n, resolutionMs, calendar = null) {
    if (!calendar) return start + n * resolutionMs;
    return addCalendarUnits(start, { months: n * calendar.months, days: n * calendar.days, timezone: calendar.timezone });
}

/**
 * Find the events that a time range touches, for a sensor whose events are calendar days, months or years.
 *
 * Days start at midnight, months on their first day, and quarters and years in January, or a whole number of periods later.
 * Where that leaves a choice, such as on which day a period of 7 days starts, the events are counted from the anchor.
 *
 * @param {number} from - The start of the range, in milliseconds since the epoch.
 * @param {number} until - The end of the range, in milliseconds since the epoch; an empty range touches the event it lies in.
 * @param {{months: number, days: number, timezone: string}} calendar - How long each event lasts, and whose calendar to use.
 * @param {number} anchor - A moment to count events from, such as the start of any event, in milliseconds since the epoch.
 * @returns {number[]} The start of each event, followed by the end of the last one.
 */
export function calendarEventEdges(from, until, calendar, anchor) {
    const { months = 0, days = 0, timezone } = calendar;
    const wall = new Date(toWallClock(anchor, timezone));
    const daysBack = months ? wall.getUTCDate() - 1 : 0;
    const monthsBack = months % 12 === 0 ? (months ? wall.getUTCMonth() : 0) : (12 % months === 0 ? wall.getUTCMonth() % months : 0);
    const first = Date.UTC(wall.getUTCFullYear(), wall.getUTCMonth() - monthsBack, wall.getUTCDate() - daysBack);
    // Step through the calendar from the first event, rather than from one event to the next, so that nothing adds up
    const edge = (n) => fromWallClock(first, { months: n * months, days: n * days, timezone });
    const averageMs = (months * 365.2425 / 12 + days) * 24 * 60 * 60 * 1000;
    let n = Math.floor((from - edge(0)) / averageMs);
    while (edge(n) > from) n--;
    while (edge(n + 1) <= from) n++;
    const edges = [edge(n), edge(n + 1)];
    while (edges[edges.length - 1] < until) edges.push(edge(++n + 1));
    return edges;
}

export function countDSTTransitions(startDate, endDate, increment) {
    let transitions = 0;
    let currentDate = new Date(startDate);
    let nextDate = new Date(startDate);

    while (currentDate <= endDate) {
        const currentOffset = currentDate.getTimezoneOffset();
        nextDate.setDate(currentDate.getDate() + increment);
        if (nextDate > endDate) {
            nextDate = endDate;
        }
        const nextOffset = nextDate.getTimezoneOffset();

        if (currentOffset !== nextOffset) {
            transitions++;
        }
        currentDate.setDate(currentDate.getDate() + increment);
    }

    return transitions;
}

/**
 * Compute suggested date range shortcuts for navigating or adjusting a simulation time window.
 *
 * The function analyzes the given start and end dates along with the minimum resolution ("hour" or "day"),
 * and returns a set of meaningful, context-aware ranges such as "⇐ day", "⇐ week", "Whole week", etc.
 *
 * Behavior:
 * - When `minRes` is "hour":
 *   - If at least one week is selected: allows navigation by ±1 day and ±1 week, and shrinking to one day.
 *   - If less than one week is selected: allows navigation by ±1 day, and growing to the full current week (Mon–Sun).
 *
 * - When `minRes` is "day":
 *   - If ≥2 weeks selected: adds navigation by ±1 week and ±1 month, and shrinking to the first full week in range.
 *   - If 1 week selected: allows navigation by ±1 week and growing to the full current month.
 *   - If less than 1 week: allows navigation by ±1 day and growing to the full current week.
 *
 * Notes:
 * - Week boundaries are calculated based on Monday as the first day of the week.
 * - Month boundaries are calculated based on the calendar month of `startDate`.
 * - All returned date ranges are arrays of two Date objects: [startDate, endDate].
 *
 * @param {Date} startDate - Start of the current selection.
 * @param {Date} endDate - End of the current selection.
 * @param {string} minRes - Minimum resolution of the data, either "hour" or "day". Default is "hour".
 * @returns {Object} An object mapping human-readable labels to corresponding [startDate, endDate] ranges.
 */
export function computeSimulationRanges(startDate, endDate, minRes = "hour") {
    if (!startDate) {
      startDate = new Date();
    }
    if (!endDate) {
      endDate = new Date();
    }

    function addDays(date, days) {
        const result = new Date(date);
        result.setDate(result.getDate() + days);
        return result;
    }
    function addWeeks(date, weeks) {
        return addDays(date, weeks * 7);
    }
    function oneWeekSelected(d1, d2) {
        return +addDays(d1, 6) <= +d2;
    }
    function twoWeeksSelected(d1, d2) {
        return +addDays(d1, 13) <= +d2;
    }
    function findFirstMonday(date) {
        const result = new Date(date);
        const day = result.getDay(); // 0 = Sunday, 1 = Monday, ..., 6 = Saturday
        const offset = (8 - day) % 7; // days until next Monday
        result.setDate(result.getDate() + offset);
        return result;
    }

    const dayOfWeek = (startDate.getDay() + 6) % 7; // 0 = Monday
    const startOfThisWeek = addDays(startDate, -dayOfWeek);
    const thisWeek = [startOfThisWeek, addDays(startOfThisWeek, 6)];
    if (minRes === "hour") {
        if (oneWeekSelected(startDate, endDate)) {
            return {
                "⇐ week": [addDays(startDate, -7), addDays(endDate, -7)],
                "⇐ day": [addDays(startDate, -1), addDays(endDate, -1)],
                "One day": [startDate, startDate],  // shrink to the first day in range
                "day ⇒": [addDays(startDate, 1), addDays(endDate, 1)],
                "week ⇒": [addDays(startDate, 7), addDays(endDate, 7)]
            };
        } else {  // less than one week selected
            return {
                "⇐ day": [addDays(startDate, -1), addDays(endDate, -1)],
                "Whole week": thisWeek,  // grow to the full week (based on the start date)
                "day ⇒": [addDays(startDate, 1), addDays(endDate, 1)]
            };
        }
    } else if (minRes === "day") {
        const year = startDate.getFullYear();
        const month = startDate.getMonth(); // 0-based

        function getMonthRange(y, m) {
            const start = new Date(y, m, 1);
            const end = new Date(y, m + 1, 1); // first day of next month
            return [start, addDays(end, -1)];
        }

        const lastMonth = getMonthRange(year, month - 1);
        const thisMonth = getMonthRange(year, month);
        const nextMonth = getMonthRange(year, month + 1);
        if (twoWeeksSelected(startDate, endDate)) {
            const firstMonday = findFirstMonday(startDate);
            return {
                "⇐ month": lastMonth,
                "⇐ week": [addDays(startDate, -7), addDays(endDate, -7)],
                "One week": [firstMonday, addDays(firstMonday, 6)],  // shrink to the first full week in range
                "week ⇒": [addDays(startDate, 7), addDays(endDate, 7)],
                "month ⇒": nextMonth
            };
        } else if (oneWeekSelected(startDate, endDate)) {
            return {
                "⇐ week": [addDays(startDate, -7), addDays(endDate, -7)],
                "Whole month": thisMonth,  // grow to the full month (based on the start date)
                "week ⇒": [addDays(startDate, 7), addDays(endDate, 7)]
            };
        } else {  // less than one week selected
            return {
                "⇐ day": [addDays(startDate, -1), addDays(endDate, -1)],
                "Whole week": thisWeek,  // grow to the full week (based on the start date)
                "day ⇒": [addDays(startDate, 1), addDays(endDate, 1)]
            };
        }
    } else {
        throw new Error(`Unsupported minimum resolution: ${minRes}`);
    }
}

/**
 * Takes a Date object and returns an ISO string with the timezone offset appended.
 *
 * The date and time written are the local clock ones, so the string names the same instant as the Date.
 *
 * @param {Date} date - The date to format
 * @returns {string} The local clock time with its offset, e.g. "2022-08-23T15:04:05.000+02:00" for 15:04 local in +02:00
 */
export function toIsoStringWithOffset(date) {
    const offset = date.getTimezoneOffset();

    const offsetHours = Math.floor(Math.abs(offset) / 60);
    const offsetMinutes = Math.abs(offset) % 60;

    // Write the local clock time, not the UTC one.
    // Appending a local offset to date.toISOString(), which is UTC, would name a different instant,
    // one that is wrong by exactly the offset.
    const pad = (value, width = 2) => String(value).padStart(width, '0');
    const localIsoString = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
        + `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`;

    return localIsoString
        + `${(offset <= 0 ? '+' : '-')}${pad(offsetHours)}:${pad(offsetMinutes)}`;
}

/**
 * Encode the query string of a relative URL to ensure proper URL encoding of special characters.
 *
 * This function preserves the base path and re-encodes the query string using URLSearchParams.
 * It ensures that characters like `+` (often mistakenly interpreted as spaces in form submissions)
 * are correctly encoded as `%2B`, along with other special characters like `:` and `&`.
 *
 * For example:
 *   Input:  "path?date=2025-06-16T00:00:00+02:00"
 *   Output: "path?date=2025-06-16T00%3A00%3A00%2B02%3A00"
 *
 * @param {string} rawUrl - A relative URL (e.g., "path?foo=bar&date=...").
 * @returns {string} The same URL with the query string safely encoded.
 */
export function encodeUrlQuery(rawUrl) {
    const [path, query] = rawUrl.split("?");
    if (!query) return rawUrl;  // No query to encode

    // URLSearchParams reads a literal "+" as an encoded space, as in form submissions,
    // which would turn the offset in "+02:00" into " 02:00" before re-encoding it.
    // Escaping it first keeps it a plus sign.
    const params = new URLSearchParams(query.replaceAll("+", "%2B"));
    return `${path}?${params.toString()}`;
}
