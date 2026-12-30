"""
Logic for loading prepared report templates.

Report templates are YAML files packaged in flexmeasures/data/templates/reports.
Each template describes a ready-made report definition: a reporter class,
a complete reporter config and a parameters skeleton in which users fill in
their own sensors (replacing the FILL_IN placeholders).
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from marshmallow import ValidationError
import yaml

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "reports"

# Placeholder value users need to replace (usually with one of their sensor IDs)
PLACEHOLDER = "FILL_IN"

# Fields (within report parameters) that determine the reporting window
TIMING_FIELDS = ("start", "end", "start-offset", "end-offset")


def _template_paths() -> list[Path]:
    return sorted(TEMPLATES_DIR.glob("*.y*ml"))


def _template_path(name: str) -> Path | None:
    for path in _template_paths():
        if path.stem == name:
            return path
    return None


def list_report_templates() -> list[dict]:
    """Load all packaged report templates (sorted by name)."""
    return [yaml.safe_load(path.read_text()) for path in _template_paths()]


def get_report_template(name: str) -> dict | None:
    """Load the packaged report template with the given name, if it exists."""
    path = _template_path(name)
    if path is None:
        return None
    return yaml.safe_load(path.read_text())


def get_report_template_text(name: str) -> str | None:
    """The raw YAML of the packaged report template with the given name, if it exists.

    Unlike `get_report_template`, this preserves the explanatory comments,
    so users can pipe the result to a file and edit it.
    """
    path = _template_path(name)
    if path is None:
        return None
    return path.read_text()


def without_fields_given_in_another_spelling(
    template_fields: dict, user_fields: dict, legacy_field_aliases: dict[str, str]
) -> dict:
    """Leave out the template's fields that the user gives in another spelling.

    A template spells its fields as they are named now, while a user may still give a field in a legacy spelling,
    such as ``consumption_price_sensor`` for the template's ``consumption-price``.
    The user's field should then replace the template's, rather than meet it, which the schema refuses as a field given in both spellings.

    :param legacy_field_aliases: each legacy spelling with the field it stands for, as `SupportsLegacyFieldAliases` takes them.
    """

    def canonical(key: str) -> str:
        return legacy_field_aliases.get(key, key)

    given = {canonical(key) for key in user_fields}
    return {
        key: value
        for key, value in template_fields.items()
        if key in user_fields or canonical(key) not in given
    }


def merge_template_parameters(
    template_parameters: dict,
    user_parameters: dict,
    user_provided_timing: bool = False,
    legacy_field_aliases: dict[str, str] | None = None,
) -> dict:
    """Merge user-provided report parameters on top of a template's parameters skeleton.

    Top-level keys provided by the user win, also over a template's key the user gives in another spelling
    (see `without_fields_given_in_another_spelling`). Timing fields are treated as a group:
    if the user provides any timing field (or `user_provided_timing` is set, e.g.
    because timing was given through CLI options), the template's recommended
    timing fields are dropped altogether.
    """
    merged = without_fields_given_in_another_spelling(
        template_parameters, user_parameters, legacy_field_aliases or {}
    )
    if user_provided_timing or any(field in user_parameters for field in TIMING_FIELDS):
        for field in TIMING_FIELDS:
            merged.pop(field, None)
    merged.update(user_parameters)
    return merged


def find_placeholders(obj: Any, root: str = "") -> list[str]:
    """List the paths of any unfilled template placeholders in the given (nested) object."""
    paths: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            paths += find_placeholders(v, f"{root}.{k}" if root else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            paths += find_placeholders(v, f"{root}[{i}]")
    elif isinstance(obj, str) and obj == PLACEHOLDER:
        paths.append(root)
    return paths


def _placeholder_locations(obj: Any, location: tuple = ()) -> list[tuple]:
    """List where each unfilled placeholder sits in the given (nested) object, as the keys and indexes leading to it."""
    if isinstance(obj, dict):
        return [
            loc
            for k, v in obj.items()
            for loc in _placeholder_locations(v, location + (k,))
        ]
    if isinstance(obj, list):
        return [
            loc
            for i, v in enumerate(obj)
            for loc in _placeholder_locations(v, location + (i,))
        ]
    if isinstance(obj, str) and obj == PLACEHOLDER:
        return [location]
    return []


def _location_path(location: tuple) -> str:
    """Spell a location the way `find_placeholders` does, such as ``input[0].sensor``."""
    path = ""
    for step in location:
        path += (
            f"[{step}]"
            if isinstance(step, int)
            else (f".{step}" if path else str(step))
        )
    return path


def _is_sensor_key(key: Any) -> bool:
    """Whether a placeholder under this key takes a sensor ID, as ``sensor`` and a key ending in ``-sensor`` do."""
    return isinstance(key, str) and (
        key == "sensor" or key.endswith(("_sensor", "-sensor"))
    )


def _placeholder_label(section_content: dict, location: tuple) -> str:
    """A short label for a placeholder, for a form to put next to the field filling it in.

    A sensor in an input or output description is labelled by that description's name, such as ``Input sensor: production``,
    the sensor of any other sensor reference by the key of that reference, such as ``Consumption price sensor`` for ``consumption-price``,
    and any other placeholder by its own key, such as ``Lower``.
    """
    key = location[-1]
    parent = section_content
    for step in location[:-1]:
        parent = parent[step]
    if key == "sensor" and len(location) >= 3 and location[0] in ("input", "output"):
        label = f"{str(location[0]).capitalize()} sensor"
        name = parent.get("name") if isinstance(parent, dict) else None
        return f"{label}: {name}" if name else label
    if key == "sensor" and len(location) >= 2 and isinstance(location[-2], str):
        key = f"{location[-2]} sensor"
    return str(key).replace("_", " ").replace("-", " ").capitalize()


def describe_placeholders(template: dict) -> list[dict]:
    """Describe each placeholder a report template leaves open, so that a form can offer one field per placeholder.

    Each description says which part of the template it is in (``config`` or ``parameters``),
    where in that part it sits (as a path and as the list of keys and indexes leading to it),
    whether it takes a sensor ID (``kind`` is ``sensor``) or another value (``kind`` is ``value``),
    and a label for the field.
    A template can name the label itself, under ``form.labels``, keyed by section and path,
    which it does where the key alone says too little, such as for the bounds passed to a method as its first argument.

    A sensor placeholder also says which sensors fit it, as far as the template's form block says so, for a form to narrow its sensor search to:
    a ``unit`` the sensor's unit converts to (under ``form.units``), a ``dimension`` its unit has (under ``form.dimensions``),
    ``same-unit`` if its sensor is in the same unit as the other placeholders listed under ``form.same-unit``,
    and ``compatible-units`` if its unit converts to theirs, for those listed under ``form.compatible-units``.
    In these, ``[*]`` stands for any index, which covers inputs a form adds as well, such as ``parameters.input[*].sensor``.
    """
    form = template.get("form") or {}
    labels = form.get("labels") or {}
    help_texts = form.get("help") or {}
    descriptions = []
    for section in ("config", "parameters"):
        content = template.get(section) or {}
        for location in _placeholder_locations(content):
            path = _location_path(location)
            description = {
                "section": section,
                "path": path,
                "location": list(location),
                "kind": "sensor" if _is_sensor_key(location[-1]) else "value",
                "label": labels.get(f"{section}.{path}")
                or _placeholder_label(content, location),
            }
            if description["kind"] == "sensor":
                description.update(_fitting_sensors(form, f"{section}.{path}"))
            help_text = next(
                (
                    help_texts[k]
                    for k in _form_keys(f"{section}.{path}")
                    if k in help_texts
                ),
                None,
            )
            if help_text:
                description["help"] = help_text
            descriptions.append(description)
    return descriptions


def _form_keys(key: str) -> tuple[str, str]:
    """The keys a form block can list a placeholder under: its own section and path, and the same with ``[*]`` for each index."""
    return key, re.sub(r"\[\d+\]", "[*]", key)


def _fitting_sensors(form: dict, key: str) -> dict:
    """What a template's form block says about the sensors that fit a sensor placeholder, by its section and path."""
    keys = _form_keys(key)
    fitting: dict[str, Any] = {}
    for form_field, description_field in (
        ("units", "unit"),
        ("dimensions", "dimension"),
    ):
        expectations = form.get(form_field) or {}
        expectation = next((expectations[k] for k in keys if k in expectations), None)
        if expectation is not None:
            fitting[description_field] = expectation
    for group in ("same-unit", "compatible-units"):
        if any(k in (form.get(group) or []) for k in keys):
            fitting[group] = True
    return fitting


def refuse_unfilled_placeholders(config: dict | None, parameters: dict | None) -> None:
    """Refuse a report definition in which any template placeholder is still unfilled.

    A placeholder left in would fail every run, or be computed with as if it were a value, without saying which value was left out.

    :raises marshmallow.ValidationError: saying what each unfilled placeholder takes, at its location in the definition, as marshmallow nests its own errors:
                                         ``{"parameters": {"input": {0: {"sensor": [<message>]}}}}``.
    """
    errors: dict = {}
    for section, content in (("config", config), ("parameters", parameters)):
        for location in _placeholder_locations(content or {}):
            at = errors
            for step in (section, *location[:-1]):
                at = at.setdefault(step, {})
            at[location[-1]] = [
                f"Replace the '{PLACEHOLDER}' template placeholder"
                f" with {'a sensor ID' if _is_sensor_key(location[-1]) else 'your own value'}."
            ]
    if errors:
        raise ValidationError(errors)
