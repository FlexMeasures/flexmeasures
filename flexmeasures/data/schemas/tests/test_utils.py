import pytest
from marshmallow import Schema, ValidationError, fields

from flexmeasures.data.models.user import Account
from flexmeasures.data.schemas.utils import (
    POSTGRES_INTEGER_MAX,
    SupportsLegacyFieldAliases,
    get_by_id,
)


@pytest.mark.parametrize(
    "account_id",
    [POSTGRES_INTEGER_MAX + 1, 8171766575, -POSTGRES_INTEGER_MAX - 2],
)
def test_get_by_id_finds_nothing_for_ids_beyond_an_integer_column(db, account_id):
    """An id that no integer column can hold matches nothing, rather than making the database refuse the query."""
    assert get_by_id(Account, account_id) is None


def test_get_by_id_finds_an_existing_model(db, setup_accounts):
    account = setup_accounts["Prosumer"]
    assert get_by_id(Account, account.id) is account


class _AliasedSchema(SupportsLegacyFieldAliases, Schema):
    legacy_field_aliases = {"source_types": "source-types"}
    source_types = fields.List(fields.Str(), data_key="source-types")


class _StrictAliasedSchema(_AliasedSchema):
    refuse_both_spellings = True


@pytest.mark.parametrize("schema_class", [_AliasedSchema, _StrictAliasedSchema])
@pytest.mark.parametrize("key", ["source-types", "source_types"])
def test_legacy_field_alias_loads_either_spelling(schema_class, key):
    assert schema_class().load({key: ["forecaster"]}) == {
        "source_types": ["forecaster"]
    }


def test_legacy_field_alias_lets_the_canonical_spelling_win_by_default():
    """Without opting in, both spellings leave the legacy key behind, which a schema refusing unknown fields refuses as such."""
    with pytest.raises(ValidationError) as e:
        _AliasedSchema().load(
            {"source-types": ["forecaster"], "source_types": ["scheduler"]}
        )
    assert e.value.messages == {"source_types": ["Unknown field."]}


def test_legacy_field_alias_refuses_both_spellings_when_asked_to():
    with pytest.raises(ValidationError) as e:
        _StrictAliasedSchema().load(
            {"source-types": ["forecaster"], "source_types": ["scheduler"]}
        )
    assert e.value.messages == {
        "source-types": [
            "Given as both 'source-types' and 'source_types'. Use only 'source-types'."
        ]
    }
