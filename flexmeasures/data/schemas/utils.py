from functools import lru_cache

import click
import marshmallow as ma
from click import get_current_context
from flask.cli import with_appcontext as with_cli_appcontext
from pint import DefinitionSyntaxError, DimensionalityError, UndefinedUnitError

from flexmeasures.utils.unit_utils import to_preferred, ur


def _format_validation_error(error: ma.exceptions.ValidationError) -> str:
    """Flatten a marshmallow validation error into a single human-readable line."""
    messages = error.messages
    if isinstance(messages, dict):
        return "; ".join(
            f"{field}: {' '.join(str(m) for m in msgs) if isinstance(msgs, list) else msgs}"
            for field, msgs in messages.items()
        )
    if isinstance(messages, list):
        return " ".join(str(message) for message in messages)
    return str(messages)


class MarshmallowClickMixin:
    def __init__(self, *args, **kwargs):

        metadata_keys = ["description", "example"]
        metadata = dict(kwargs.get("metadata", {}))
        for key in metadata_keys:
            value = kwargs.pop(key, None)
            if value is not None:
                metadata[key] = value
        if metadata:
            kwargs["metadata"] = metadata

        super().__init__(*args, **kwargs)
        self.name = self.__class__.__name__
        self.__name__ = self.name

    def get_metavar(self, param, **kwargs):
        return self.__class__.__name__

    def convert(self, value, param, ctx, **kwargs):
        try:
            return self.deserialize(value, **kwargs)
        except ma.exceptions.ValidationError as e:
            raise click.exceptions.BadParameter(e, ctx=ctx, param=param)

    def __call__(self, value):
        """Support click.FuncParamType by behaving like a conversion callable.

        We raise a click error rather than a ValueError, because click.FuncParamType
        turns a ValueError into a message that shows only the offending value
        (`self.fail(value, ...)`), which would swallow the validation message
        (e.g. "No account found with id 9999.").
        """
        try:
            return self.deserialize(value)
        except ma.exceptions.ValidationError as e:
            raise click.exceptions.BadParameter(_format_validation_error(e)) from e


#: The largest id an integer column can hold, which all our id columns are.
POSTGRES_INTEGER_MAX = 2**31 - 1


def get_by_id(model_class, id: int):
    """Look up a model by its id, or return None if there is none, including for an id that no integer column can hold.

    Unlike psycopg2, which wrote such an id into the query, where it simply matched nothing,
    psycopg 3 sends it as a bigint, which the database refuses to cast to the integer id column.
    """
    from flexmeasures.data import db

    if not -POSTGRES_INTEGER_MAX - 1 <= id <= POSTGRES_INTEGER_MAX:
        return None
    return db.session.get(model_class, id)


class FMValidationError(ma.exceptions.ValidationError):
    """
    Custom validation error class.
    It differs from the classic validation error by having two
    attributes, according to the USEF 2015 reference implementation.
    Subclasses of this error might adjust the `status` attribute accordingly.
    """

    result = "Rejected"
    status = "UNPROCESSABLE_ENTITY"


def with_appcontext_if_needed():
    """Execute within the script's application context, in case there is one.

    An exception is any server ``run`` command (e.g. ``flexmeasures run`` or ``flask run``),
    which has a click context at the time the decorator is called,
    but no longer has a click context at the time the decorated function is called,
    which, typically, is a request to the running FlexMeasures server.

    The check walks up the entire context chain so it handles both:
    - ``flask run``: modules are imported while the ``run`` subcommand context is *current*
      (``ctx.info_name == "run"``, ``ctx.invoked_subcommand is None``).
    - ``flexmeasures run``: modules are imported at group level, where the parent context
      has ``invoked_subcommand == "run"``.
    """

    def decorator(f):
        ctx = get_current_context(silent=True)
        # Walk up the context chain: if any level is a "run" command we are serving HTTP
        # requests and must NOT wrap with the CLI app-context decorator.
        check = ctx
        while check is not None:
            if check.info_name == "run" or check.invoked_subcommand == "run":
                return f
            check = check.parent
        if ctx is not None:
            return with_cli_appcontext(f)
        return f

    return decorator


@lru_cache(maxsize=4096)
def _parse_quantity_cached(text: str) -> ur.Quantity:
    return ur.Quantity(text)


def _parse_quantity(value) -> ur.Quantity:
    """Parse a value into a quantity, remembering the result for strings (parsing with pint is slow, and the same few strings recur).

    Quantities are not changed in place by the arithmetic used here, so sharing one is safe.
    """
    if isinstance(value, str):
        return _parse_quantity_cached(value)
    return ur.Quantity(value)


def convert_to_quantity(value: str, to_unit: str) -> ur.Quantity:
    """Convert value to quantity in the given unit.

    :param value:       Value to convert.
    :param to_unit:     Unit to convert to. If the unit starts with a '/',
                        the value can have any unit, and the unit is used as the denominator.
    :returns:           Quantity in the desired unit.
    """
    if to_unit.startswith("/") and len(to_unit) < 2:
        raise ValueError(f"Variable `to_unit='{to_unit}'` must define a denominator.")
    try:
        if to_unit.startswith("/"):
            return to_preferred(
                _parse_quantity(value) * _parse_quantity(to_unit[1:])
            ) / _parse_quantity(to_unit[1:])
        return _parse_quantity(value).to(_parse_quantity(to_unit))
    except DimensionalityError as e:
        raise FMValidationError(f"Cannot convert value `{value}` to '{to_unit}'") from e
    except (AssertionError, DefinitionSyntaxError, UndefinedUnitError) as e:
        raise FMValidationError(
            f"Cannot convert value '{value}' to a valid quantity. {e}"
        )


def snake_to_kebab(key: str) -> str:
    """Convert snake_case to kebab-case."""
    return key.replace("_", "-")


def kebab_to_snake(key: str) -> str:
    """Convert kebab-case to snake_case."""
    return key.replace("-", "_")


class SupportsLegacyFieldAliases:
    """Mixin that lets a request schema accept legacy field names as aliases for their canonical replacements.

    Subclasses set `legacy_field_aliases`, a dict mapping a legacy incoming
    key (as sent by an older client) to the schema's current, canonical
    `data_key`. This lets us rename a public request field without breaking
    clients that still send the old name: both are accepted, and only the
    canonical field ends up being deserialized.

    This is for request fields only. Response fields can't "accept either"
    key on the way out, so backward compatibility there means including both
    keys in the response body instead (see e.g. `job`/`schedule` in the
    scheduling trigger response).
    """

    legacy_field_aliases: dict[str, str] = {}

    # Where a field is given in both spellings, the canonical one wins by default.
    # Set this to True to refuse such a message instead, naming both spellings,
    # for a schema whose messages are written by hand (such as a report's parameters) rather than merged from several request locations.
    refuse_both_spellings: bool = False

    @ma.pre_load
    def _apply_legacy_field_aliases(self, data, **kwargs):
        if not hasattr(data, "items") or not self.legacy_field_aliases:
            return data
        # Skip entirely when nothing to alias, so schemas that don't touch
        # this hook's keys never pay for a copy.
        if not any(legacy_key in data for legacy_key in self.legacy_field_aliases):
            return data
        if self.refuse_both_spellings:
            # The spellings each field is given in, the canonical one first; a field may have several legacy spellings.
            given: dict[str, list[str]] = {}
            for legacy_key, canonical_key in self.legacy_field_aliases.items():
                if legacy_key in data:
                    given.setdefault(
                        canonical_key, [canonical_key] if canonical_key in data else []
                    ).append(legacy_key)
            errors = {
                canonical_key: [
                    f"Given as both '{spellings[0]}' and '{spellings[1]}'. Use only '{canonical_key}'."
                ]
                for canonical_key, spellings in given.items()
                if len(spellings) > 1
            }
            if errors:
                raise ma.ValidationError(errors)
        # Some incoming `data` objects are a MultiDict (e.g. when webargs
        # represents a JSON list as repeated keys), and other `@pre_load`
        # hooks may rely on MultiDict methods like `getlist` for keys we
        # don't touch here (e.g. `AssetTriggerSchema.normalize_flex_context_format`).
        # `.copy()` preserves the original mapping type; plain dict-item
        # assignment/pop on it is safe for our single-valued legacy keys.
        aliased = data.copy() if hasattr(data, "copy") else dict(data)
        for legacy_key, canonical_key in self.legacy_field_aliases.items():
            if legacy_key in aliased and canonical_key not in aliased:
                aliased[canonical_key] = aliased.pop(legacy_key)
        return aliased
