/**
 * What the user editor on the user page submits (see users/user.html).
 *
 * The page owns the form, the role tags and the toast; this module works out the body to send,
 * so that it can be reasoned about, and tested, without a browser page.
 */

/**
 * The role IDs to send for a set of role names.
 *
 * The page knows the ID of every role, also of roles it does not offer (such as admin),
 * so that a role which is left alone keeps its ID rather than becoming null.
 * A name without an ID is left out rather than sent as null.
 *
 * @param {Iterable<string>} roleNames - The names of the roles to send.
 * @param {Object} roleIds - The ID of each role, by name.
 * @returns {number[]} - The IDs of the roles that are known.
 */
export function roleIdsForRoleNames(roleNames, roleIds) {
  return Array.from(roleNames)
    .map((name) => roleIds[name])
    .filter((id) => id !== undefined && id !== null);
}

/**
 * The body to PATCH to `/api/v3_0/users/<id>`, holding only the fields that changed.
 *
 * Roles are sent as their IDs, and an unchanged role set is left out altogether.
 * With `canEditSecurityFields` false, as on one's own page, the roles and the active status are left out,
 * because the API forbids editing those of oneself; the form disables them as well.
 *
 * @param {Object} options - What the form holds.
 * @param {Object} options.fields - The form's entries, as read by `Object.fromEntries(new FormData(form).entries())`.
 * @param {Iterable<string>} options.currentRoles - The names of the roles shown as tags.
 * @param {Object} options.roleIds - The ID of each role, by name.
 * @param {Object} options.user - The user as the page was rendered, with `flexmeasures_roles` as IDs.
 * @param {boolean} [options.canEditSecurityFields=true] - Whether the roles and active status may be sent.
 * @returns {Object} - The fields to send; empty when nothing changed.
 */
export function userUpdatePayload({
  fields,
  currentRoles,
  roleIds,
  user,
  canEditSecurityFields = true,
}) {
  const data = { ...fields };
  // The role tags are sent as their IDs below, and the hidden input only holds the names the tags show.
  delete data.roles;
  if (canEditSecurityFields) {
    data.flexmeasures_roles = roleIdsForRoleNames(currentRoles, roleIds);
    // A checkbox reports 'on' when it is ticked, and the API takes a boolean.
    data.active = String(data.active === "on");
  } else {
    delete data.active;
  }
  return changedFields(data, user);
}

/**
 * The fields whose value differs from the user as the page was rendered.
 *
 * @param {Object} data - The values from the form.
 * @param {Object} user - The user as the page was rendered.
 * @returns {Object} - The changed fields.
 */
function changedFields(data, user) {
  return Object.keys(data).reduce((changed, key) => {
    const value = data[key];
    const unchanged = Array.isArray(value)
      ? JSON.stringify(value) === JSON.stringify(user[key])
      : value === user[key];
    if (!unchanged) {
      changed[key] = value;
    }
    return changed;
  }, {});
}
