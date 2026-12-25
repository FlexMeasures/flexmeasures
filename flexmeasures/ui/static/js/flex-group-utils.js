/**
 * Helpers for the `group` field in the flex-model editor on the asset properties page (assets/asset_properties.html).
 *
 * The field holds one membership, such as {"asset": 7}, or a list of them for a device that belongs to several groups,
 * such as [{"asset": 7, "share": "1/3"}, {"asset": 8, "share": "1/3"}].
 * These helpers read and edit either form, and never change the value they are given.
 */

import { isUnsetSensorReference, referenceWithSensor } from "./flex-context-utils.js";

/**
 * The memberships a `group` field holds.
 *
 * @param {*} value - The field's value, or a placeholder such as null or "Not Set".
 * @returns {Object[]} - The memberships, none where the field is not set.
 */
export function groupMemberships(value) {
  const entries = Array.isArray(value) ? value : [value];
  return entries.filter((entry) => entry !== null && typeof entry === "object");
}

/**
 * The field's value for the given memberships: a single one is not wrapped in a list, and none leaves the field unset.
 *
 * @param {Object[]} memberships
 * @returns {Object|Object[]|null}
 */
export function groupValue(memberships) {
  if (memberships.length === 0) return null;
  return memberships.length === 1 ? memberships[0] : memberships;
}

/**
 * Whether the field names the given asset as a group.
 *
 * @param {*} value - The field's value.
 * @param {number} assetId
 * @returns {boolean}
 */
export function namesGroupAsset(value, assetId) {
  return groupMemberships(value).some(
    (membership) => "asset" in membership && String(membership["asset"]) === String(assetId)
  );
}

/**
 * The field's value after joining one more group.
 *
 * A group the field names already is not added again.
 * A sensor takes the place of one that was deleted, if any, and keeps that membership's share.
 *
 * @param {*} value - The field's value.
 * @param {string} kind - "asset" or "sensor", for what represents the group.
 * @param {number} id - The ID of that asset or sensor.
 * @returns {Object|Object[]}
 */
export function joinGroup(value, kind, id) {
  const memberships = groupMemberships(value);
  if (memberships.some((membership) => String(membership[kind]) === String(id))) {
    return groupValue(memberships);
  }
  const unset = kind === "sensor" ? memberships.findIndex(isUnsetSensorReference) : -1;
  if (unset >= 0) {
    return groupValue(
      memberships.map((membership, index) => (index === unset ? referenceWithSensor(membership, id) : membership))
    );
  }
  return groupValue([...memberships, { [kind]: id }]);
}

/**
 * The field's value after leaving a group.
 *
 * @param {*} value - The field's value.
 * @param {number} index - The position of the membership to drop.
 * @returns {Object|Object[]|null}
 */
export function leaveGroup(value, index) {
  return groupValue(groupMemberships(value).filter((_, position) => position !== index));
}

/**
 * The field's value after setting which share of the device's power counts towards a group.
 *
 * @param {*} value - The field's value.
 * @param {number} index - The position of the membership.
 * @param {string} share - The share as typed, such as "1/3" or "50%"; without one, the device counts in full.
 * @returns {Object|Object[]|null}
 */
export function setGroupShare(value, index, share) {
  const typed = String(share ?? "").trim();
  return groupValue(
    groupMemberships(value).map((membership, position) => {
      if (position !== index) return membership;
      const { share: _, ...reference } = membership;
      return typed === "" ? reference : { ...reference, share: typed };
    })
  );
}
