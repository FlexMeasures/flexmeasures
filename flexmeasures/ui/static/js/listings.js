// The listings of users and assets, as the user and asset listings and the organisation page show them.
//
// Each takes the selectors of its table, search box, record count and filter switches,
// and, on an organisation's page, that organisation, whose column it then leaves out.

import { escapeHtml } from "./ui-utils.js";
import { initListingTable, avatarHtml, badgesHtml, organisationHtml, roleLabel, timeAgoHtml } from "./listing-table.js";

const FALLBACK_ASSET_ICON = "/ui/static/icons/fa-solid/question-circle.svg";

const isOn = (selector) => Boolean(selector) && $(selector).is(":checked");

/** One row of a user listing; names and emails are user-defined, and DataTables inserts cells as HTML, so they are escaped. */
export function userRow(user) {
  return {
    id: user.id,
    user: `<div class="fm-name-cell">${avatarHtml(user.username, user.id)}<div><span class="fm-name">${escapeHtml(user.username)}</span><span class="fm-subtext"><a href="mailto:${escapeHtml(user.email)}" title="Mail this user">${escapeHtml(user.email)}</a></span></div></div>`,
    account: organisationHtml(user.account),
    roles: badgesHtml(user.flexmeasures_roles.map(roleLabel)),
    lastLogin: timeAgoHtml(user.last_login_at),
    lastSeen: timeAgoHtml(user.last_seen_at),
    timezone: escapeHtml(user.timezone),
    active: user.active
      ? '<span class="fm-badge fm-badge-active">Active</span>'
      : '<span class="fm-badge fm-badge-inactive">Inactive</span>',
    url: `/users/${Number(user.id)}`,
  };
}

/** The columns of a user listing, leaving out the organisation on an organisation's own page. */
export function userColumns({ showOrganisation = true } = {}) {
  return [
    { data: "id", name: "id", title: "ID", className: "fm-id" },
    { data: "user", name: "username", title: "User" },
    ...(showOrganisation ? [{ data: "account", title: "Organisation", orderable: false }] : []),
    { data: "roles", title: "Roles", orderable: false },
    { data: "lastLogin", name: "lastLogin", title: "Last login" },
    { data: "lastSeen", name: "lastSeen", title: "Last seen" },
    { data: "timezone", title: "Timezone", orderable: false, className: "fm-muted" },
    { data: "active", title: "Status", orderable: false },
    { data: "url", title: "URL", className: "d-none", orderable: false },
  ];
}

/**
 * Turn a table into a user listing.
 *
 * @param {object} options
 * @param {string} options.table             Selector of the table.
 * @param {string} [options.search]          Selector of its search box.
 * @param {string} [options.count]           Selector of the element showing the number of users.
 * @param {string} [options.inactiveSwitch]  Selector of the switch to include inactive users.
 * @param {number} [options.accountId]       Only list the users of this organisation, and leave out the organisation column.
 * @returns The DataTables API of the table.
 */
export function initUserListing({ table, search, count, inactiveSwitch, accountId = null }) {
  const api = initListingTable({
    table,
    search,
    count,
    endpoint: "/api/v3_0/users",
    noun: { one: "user", many: "users" },
    countNoun: () => (isOn(inactiveSwitch) ? { one: "user", many: "users" } : { one: "active user", many: "active users" }),
    extraParams: () => ({ include_inactive: isOn(inactiveSwitch), account: accountId }),
    columns: userColumns({ showOrganisation: accountId === null }),
    mapRow: userRow,
  });
  if (inactiveSwitch) $(inactiveSwitch).on("change", () => api.ajax.reload());
  return api;
}

/** Latitude and longitude, rounded to about ten metres, or a dash if the asset has no location. */
export function locationHtml(latitude, longitude) {
  if (latitude == null || longitude == null) return '<span class="fm-muted">—</span>';
  const coordinates = `${Number(latitude).toFixed(4)}, ${Number(longitude).toFixed(4)}`;
  return `<span class="fm-location" title="Latitude, longitude"><i class="fa fa-map-marker" aria-hidden="true"></i>${coordinates}</span>`;
}

/** One row of an asset listing; names and types are user-defined, and DataTables inserts cells as HTML, so they are escaped. */
export function assetRow(asset, assetTypeIcons = {}) {
  const assetType = asset.generic_asset_type.name;
  const icon = assetTypeIcons[assetType] || FALLBACK_ASSET_ICON;
  const id = Number(asset.id);
  return {
    id: id,
    name: `<div class="fm-name-cell"><span class="fm-asset-icon"><img src="${escapeHtml(icon)}" alt=""></span><span class="fm-name">${escapeHtml(asset.name)}</span></div>`,
    asset_type: `<span class="fm-badge">${escapeHtml(assetType)}</span>`,
    owner: organisationHtml(asset.owner),
    location: locationHtml(asset.latitude, asset.longitude),
    num_sensors: asset.sensors.length,
    status: `<a class="fm-row-action" href="/assets/${id}/status" title="See whether this asset's sensors are up to date"><i class="fa fa-heartbeat" aria-hidden="true"></i>Status</a>`,
    url: `/assets/${id}`,
  };
}

/** The columns of an asset listing, leaving out the organisation on an organisation's own page. */
export function assetColumns({ showOrganisation = true } = {}) {
  return [
    { data: "id", name: "id", title: "ID", className: "fm-id" },
    { data: "name", name: "name", title: "Asset" },
    { data: "asset_type", name: "asset_type", title: "Type" },
    ...(showOrganisation ? [{ data: "owner", name: "owner", title: "Organisation" }] : []),
    { data: "location", title: "Location", orderable: false },
    { data: "num_sensors", title: "Sensors", orderable: false, className: "text-end fm-num" },
    { data: "status", title: "", orderable: false, className: "text-end fm-shrink" },
    { data: "url", title: "URL", className: "d-none", orderable: false },
  ];
}

/**
 * Turn a table into an asset listing.
 *
 * @param {object} options
 * @param {string} options.table              Selector of the table.
 * @param {string} [options.search]           Selector of its search box.
 * @param {string} [options.count]            Selector of the element showing the number of assets.
 * @param {string} [options.topLevelSwitch]   Selector of the switch to list top-level assets only.
 * @param {string} [options.publicSwitch]     Selector of the switch to include public assets.
 * @param {object} [options.assetTypeIcons]   The icon of each asset type, by name.
 * @param {number} [options.accountId]        Only list the assets of this organisation, and leave out the organisation column unless public assets can be included.
 * @returns The DataTables API of the table.
 */
export function initAssetListing({ table, search, count, topLevelSwitch, publicSwitch, assetTypeIcons = {}, accountId = null }) {
  const api = initListingTable({
    table,
    search,
    count,
    endpoint: "/api/v3_0/assets",
    noun: { one: "asset", many: "assets" },
    extraParams: () => ({
      fields: "id|name|generic_asset_type|owner|latitude|longitude|sensors",
      // depth=0 keeps the descendants of top-level assets out of the list
      depth: isOn(topLevelSwitch) ? 0 : null,
      account: accountId,
      all_accessible: accountId === null ? true : null,
      // all_accessible would include public assets on its own, so we always state the choice.
      include_public: isOn(publicSwitch),
    }),
    // With public assets included, an organisation's listing shows them as public in the organisation column.
    columns: assetColumns({ showOrganisation: accountId === null || Boolean(publicSwitch) }),
    mapRow: (asset) => assetRow(asset, assetTypeIcons),
  });
  for (const selector of [topLevelSwitch, publicSwitch]) {
    if (selector) $(selector).on("change", () => api.ajax.reload());
  }
  return api;
}
