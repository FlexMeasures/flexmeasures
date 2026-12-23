// Shared look and behaviour of the listings of organisations, assets and users.
//
// Each listing is a DataTables table filled from a paginated API endpoint.
// This module builds the API URL, keeps the page's search box and record count in step with the table,
// and renders the cells the listings have in common, such as avatars, badges and times.

import { escapeHtml } from "./ui-utils.js";

// Role names are internal identifiers, so show them in plain words.
const ROLE_LABELS = {
  admin: "Admin",
  "admin-reader": "Admin reader",
  "account-admin": "Organisation admin",
  "account-member": "Member",
  "account-reader": "Reader",
  "account-data-integrator": "Data integrator",
  consultant: "Consultant",
};

/**
 * A role name in plain words.
 * Roles we have no label for are spelled out from their name, with "account" read as "organisation".
 */
export function roleLabel(role) {
  if (role in ROLE_LABELS) return ROLE_LABELS[role];
  const words = String(role).replace(/account/gi, "organisation").replace(/[-_]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Up to two initials of a name, such as "AE" for "Ada Example" or "S" for "seita". */
export function initials(name) {
  const words = String(name ?? "").trim().split(/\s+/).filter((word) => /[\p{L}\p{N}]/u.test(word));
  if (words.length === 0) return "?";
  const first = Array.from(words[0])[0];
  const last = words.length > 1 ? Array.from(words[words.length - 1])[0] : "";
  return (first + last).toUpperCase();
}

/** A hue on the colour wheel for an ID, so each record keeps its avatar colour across pages and visits. */
export function avatarHue(id) {
  // 137.5° is the golden angle, which spreads consecutive IDs far apart.
  return Math.round((Number(id) * 137.508) % 360);
}

/** A round avatar with the initials of a name. */
export function avatarHtml(name, id, { small = false } = {}) {
  const sizeClass = small ? " fm-avatar-sm" : "";
  return `<span class="fm-avatar${sizeClass}" style="--fm-avatar-hue: ${avatarHue(id)}" aria-hidden="true">${escapeHtml(initials(name))}</span>`;
}

/** Badges for a list of labels; an empty list shows a dash. */
export function badgesHtml(labels, { variant = "" } = {}) {
  if (!labels || labels.length === 0) return '<span class="fm-muted">—</span>';
  const variantClass = variant ? ` fm-badge-${variant}` : "";
  return labels.map((label) => `<span class="fm-badge${variantClass}">${escapeHtml(label)}</span>`).join(" ");
}

/**
 * Parse an API timestamp.
 * The API gives times with an offset; one without is read as UTC, which is how FlexMeasures stores them, rather than as local time.
 */
export function parseApiTime(timestamp) {
  if (!timestamp) return null;
  const hasOffset = /(Z|[+-]\d{2}:?\d{2})$/.test(timestamp);
  const date = new Date(hasOffset ? timestamp : `${timestamp}Z`);
  return isNaN(date.getTime()) ? null : date;
}

/**
 * A time as people say it ("3 minutes ago", or a date for older times), with the full local time on hover.
 * Uses getHumanFriendlyDeltaOrTimeStr from flexmeasures.js, which every page loads.
 */
export function timeAgoHtml(timestamp) {
  const date = parseApiTime(timestamp);
  if (date === null) return '<span class="fm-muted">Never</span>';
  // flexmeasures.js is a classic script that a page (or a test) may not have loaded.
  const friendly = typeof getHumanFriendlyDeltaOrTimeStr === "function"
    ? getHumanFriendlyDeltaOrTimeStr(date.toISOString(), { dateOnlyForOlder: true })
    : date.toLocaleString();
  return `<span title="${escapeHtml(date.toLocaleString())}">${escapeHtml(friendly)}</span>`;
}

/** A link to an organisation, with its avatar; a record without one is public. */
export function organisationHtml(account) {
  if (account == null) return '<span class="fm-badge fm-badge-public">Public</span>';
  return `<a class="fm-org-link" href="/accounts/${Number(account.id)}" title="View this organisation">${avatarHtml(account.name, account.id, { small: true })}<span>${escapeHtml(account.name)}</span></a>`;
}

/** A count of records, such as "1 user", "5 users" or "2 of 5 users" while a search narrows them down. */
export function countText(shown, total, noun) {
  const nounFor = (n) => (n === 1 ? noun.one : noun.many);
  if (shown === total) return `${total} ${nounFor(total)}`;
  return `${shown} of ${total} ${nounFor(total)}`;
}

/**
 * The URL to ask an API endpoint for one page of a listing, from what DataTables asks for.
 * Each column names the API field it sorts by in its `name`, so a column may render HTML and still sort.
 */
export function listingApiUrl(endpoint, request, extraParams = {}) {
  const params = new URLSearchParams();
  params.set("page", String(Math.floor(request.start / request.length) + 1));
  params.set("per-page", String(request.length));
  const search = request.search?.value ?? "";
  if (search.length > 0) params.set("filter", search);
  const order = request.order?.[0];
  const sortBy = order ? request.columns[order.column]?.name : "";
  if (sortBy) {
    params.set("sort-by", sortBy);
    params.set("sort-dir", order.dir === "desc" ? "desc" : "asc");
  }
  for (const [key, value] of Object.entries(extraParams)) {
    if (value !== undefined && value !== null) params.set(key, String(value));
  }
  return `${endpoint}?${params.toString()}`;
}

/**
 * Turn a table into a listing filled from a paginated API endpoint.
 *
 * @param {object} options
 * @param {string} options.table           Selector of the table element.
 * @param {string} options.endpoint        API path, such as "/api/v3_0/users".
 * @param {Array}  options.columns         DataTables columns; `name` is the API field a sortable column sorts by.
 * @param {Function} options.mapRow        Turns one record from the API into one row object.
 * @param {Function} [options.extraParams] Returns further query parameters, read anew on each request.
 * @param {{one: string, many: string}} options.noun What a record is called, for the count and empty states.
 * @param {Function} [options.countNoun]  Returns what a record is called in the count, if that depends on the filters, such as "active user".
 * @param {string} [options.search]        Selector of the search box.
 * @param {string} [options.count]         Selector of the element that shows the number of records.
 * @param {Array}  [options.order]         Initial order, by default by the first column.
 * @returns The DataTables API of the table.
 */
export function initListingTable({ table, endpoint, columns, mapRow, extraParams = () => ({}), noun, countNoun = () => noun, search, count, order = [[0, "asc"]] }) {
  const $table = $(table);
  const api = $table.DataTable({
    serverSide: true,
    processing: false,
    order: order,
    columns: columns,
    autoWidth: false,
    // The table, then a footer with the page length, the record range and the pages; the search box sits above the table instead.
    dom: 'rt<"fm-listing-footer"<"fm-listing-length"l><"fm-listing-info"i><"fm-listing-pages"p>>',
    lengthMenu: [[10, 25, 50, 100], [10, 25, 50, 100]],
    language: {
      lengthMenu: "Rows per page _MENU_",
      info: "_START_–_END_ of _TOTAL_",
      infoEmpty: "",
      infoFiltered: "",
      zeroRecords: `No ${noun.many} match your search`,
      emptyTable: `No ${noun.many} yet`,
      paginate: { previous: "‹", next: "›" },
    },
    createdRow: function (row) {
      row.classList.add("fm-listing-row");
    },
    ajax: function (request, callback) {
      $.ajax({
        type: "get",
        url: listingApiUrl(endpoint, request, extraParams()),
        success: function (response) {
          callback({
            data: response.data.map(mapRow),
            recordsTotal: response["num-records"],
            recordsFiltered: response["filtered-records"],
          });
          if (count) {
            $(count).text(countText(response["filtered-records"], response["num-records"], countNoun()));
          }
        },
        error: function (request, status, error) {
          showToast(`Could not load the ${noun.many}: ${escapeHtml(error || status)}`, "error");
          callback({ data: [], recordsTotal: 0, recordsFiltered: 0 });
        },
      });
    },
  });

  if (search) {
    const $search = $(search);
    // The table remembers its last search between visits, so show it.
    $search.val(api.search());
    let pending = null;
    $search.on("input", function () {
      clearTimeout(pending);
      const value = this.value;
      pending = setTimeout(() => api.search(value).draw(), 250);
    });
  }
  return api;
}

/**
 * Turn a table into a listing of rows the page already holds, searched and sorted in the browser.
 *
 * @param {object} options
 * @param {string} options.table   Selector of the table element.
 * @param {Array}  options.rows    The rows, as mapRow of initListingTable would make them.
 * @param {Array}  options.columns DataTables columns.
 * @param {{one: string, many: string}} options.noun What a record is called, for the count and empty states.
 * @param {string} [options.search] Selector of the search box.
 * @param {string} [options.count]  Selector of the element that shows the number of records.
 * @param {Array}  [options.order]  Initial order, by default by the first column.
 * @returns The DataTables API of the table.
 */
export function initLocalListingTable({ table, rows, columns, noun, search, count, order = [[0, "asc"]] }) {
  const api = $(table).DataTable({
    data: rows,
    order: order,
    columns: columns,
    autoWidth: false,
    dom: 'rt<"fm-listing-footer"<"fm-listing-length"l><"fm-listing-info"i><"fm-listing-pages"p>>',
    lengthMenu: [[10, 25, 50, 100], [10, 25, 50, 100]],
    language: {
      lengthMenu: "Rows per page _MENU_",
      info: "_START_–_END_ of _TOTAL_",
      infoEmpty: "",
      infoFiltered: "",
      zeroRecords: `No ${noun.many} match your search`,
      emptyTable: `No ${noun.many} yet`,
      paginate: { previous: "‹", next: "›" },
    },
    createdRow: function (row) {
      row.classList.add("fm-listing-row");
    },
  });
  const showCount = () => {
    if (count) $(count).text(countText(api.rows({ search: "applied" }).count(), rows.length, noun));
  };
  api.on("draw", showCount);
  showCount();
  if (search) {
    const $search = $(search);
    $search.val(api.search());
    $search.on("input", function () {
      api.search(this.value).draw();
    });
  }
  return api;
}
