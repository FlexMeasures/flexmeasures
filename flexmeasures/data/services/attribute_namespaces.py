"""
Audit entries for changes to the attributes of an asset or sensor, one per namespace.

A namespace is a top-level key of the attributes, such as ``s2``, which groups the details of one connector.
"""

from __future__ import annotations

_MISSING = object()


def attribute_namespace_changes(old: dict | None, new: dict | None) -> list[str]:
    """Describe each namespace that was added, changed or removed, with its full old and new value.

    A namespace that was added reads ``From: None``, one that was removed reads ``To: None``.
    The values are not shortened here,
    but the audit log keeps at most 500 characters of an entry (cutting out the middle, see ``AssetAuditLog.add_record``).

    :param old: The attributes before the change.
    :param new: The attributes after the change.
    :returns:   One audit entry per namespace that changed, e.g. ``Updated attributes.s2, From: {...}, To: {...}``.

    Example::

        >>> for entry in attribute_namespace_changes({"s2": {"a": 1}, "x": 1}, {"s2": {"a": 2}, "y": 2}):
        ...     print(entry)
        Updated attributes.s2, From: {'a': 1}, To: {'a': 2}
        Updated attributes.x, From: 1, To: None
        Updated attributes.y, From: None, To: 2
    """
    old = old or {}
    new = new or {}
    changes = []
    for key in list(old) + [key for key in new if key not in old]:
        old_value, new_value = old.get(key, _MISSING), new.get(key, _MISSING)
        if old_value == new_value:
            continue
        changes.append(
            f"Updated attributes.{key}, From: {None if old_value is _MISSING else old_value}, To: {None if new_value is _MISSING else new_value}"
        )
    return changes
