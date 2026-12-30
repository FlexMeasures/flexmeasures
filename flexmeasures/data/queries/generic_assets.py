from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from itertools import groupby
from flask_login import current_user

from sqlalchemy import and_, select, Select, literal, or_, union_all
from sqlalchemy.orm import aliased
from flexmeasures.data import db
from flexmeasures.auth.policy import user_has_admin_access

from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.user import Account
from flexmeasures.data.queries.utils import (
    id_prefix_filter,
    potentially_limit_assets_query_to_accounts,
)
from flexmeasures.utils.flexmeasures_inflection import capitalize, pluralize


def asset_and_ancestor_ids(asset_id: int | None) -> list[int]:
    """List the given asset and all of its ancestors, nearest first.

    Walks up the tree one asset at a time, so keep the number of calls low on hot paths.
    A cycle in the tree (which should not occur) stops the walk rather than looping forever.
    """
    asset_ids: list[int] = []
    while asset_id is not None and asset_id not in asset_ids:
        asset_ids.append(asset_id)
        asset = db.session.get(GenericAsset, asset_id)
        if asset is None:
            break
        asset_id = asset.parent_asset_id
    return asset_ids


def asset_is_in_subtree(root_asset_id: int, candidate_asset_id: int) -> bool:
    """Return whether an asset is the given root or one of its descendants."""
    return root_asset_id in asset_and_ancestor_ids(candidate_asset_id)


def query_assets_by_type(
    type_names: list[str] | str,
    account_id: int | None = None,
    query: Select | None = None,
) -> Select:
    """
    Return a query which looks for GenericAssets by their type.

    :param type_names: Pass in a list of type names or only one type name.
    :param account_id: Pass in an account ID if you want to query an account other than your own. This only works for admins. Public assets are always queried.
    :param query: Pass in an existing Query object if you have one.
    """
    if not query:
        query = select(GenericAsset)
    query = query.join(GenericAssetType).filter(
        GenericAsset.generic_asset_type_id == GenericAssetType.id
    )
    if isinstance(type_names, str):
        query = query.filter(GenericAssetType.name == type_names)
    else:
        query = query.filter(GenericAssetType.name.in_(type_names))
    query = potentially_limit_assets_query_to_accounts(query, account_id)
    return query


def get_location_queries(
    account_id: int | None = None,
) -> dict[str, Select[tuple[GenericAsset]]]:
    """
    Make queries for grouping assets by location.

    We group EVSE assets by location (if they share a location, they belong to the same Charge Point)
    Like get_asset_group_queries, the values in the returned dict still need an executive call, like all(), count() or first(). Note that this function will still load and inspect assets to do its job.

    The Charge Points are named on the basis of the first EVSE in their list,
    using either the whole EVSE name or that part that comes before a " -" delimiter. For example, if:
        evse_name = "Seoul Hilton - charger 1"
    then:
        charge_point_name = "Seoul Hilton (Charge Point)"

    A Charge Point is a special case. If all assets on a location are of type EVSE,
    we can call the location a "Charge Point".

    :param account_id: Pass in an account ID if you want to query an account other than your own. This only works for admins. Public assets are always queried.
    """
    asset_queries = {}
    all_assets = db.session.scalars(
        potentially_limit_assets_query_to_accounts(select(GenericAsset), account_id)
    ).all()
    loc_groups = group_assets_by_location(all_assets)
    for loc_group in loc_groups:
        if len(loc_group) == 1:
            continue
        location_type = "(Location)"
        if all(
            [
                asset.asset_type.name in ["one-way_evse", "two-way_evse"]
                for asset in loc_group
            ]
        ):
            location_type = "(Charge Point)"
        location_name = f"{loc_group[0].name.split(' -')[0]} {location_type}"
        location_query = select(GenericAsset).filter(
            GenericAsset.name.in_([asset.name for asset in loc_group])
        )
        asset_queries[location_name] = potentially_limit_assets_query_to_accounts(
            location_query, account_id
        )
    return asset_queries


def group_assets_by_location(
    asset_list: list[GenericAsset],
) -> list[list[GenericAsset]]:
    groups = []

    def key_function(x):
        return x.location if x.location else ()

    sorted_asset_list = sorted(asset_list, key=key_function)
    for _k, g in groupby(sorted_asset_list, key=key_function):
        groups.append(list(g))
    return groups


def get_asset_group_queries(
    group_by_type: bool = True,
    group_by_account: bool = False,
    group_by_location: bool = False,
    custom_aggregate_type_groups: dict[str, list[str]] | None = None,
) -> dict[str, Select]:
    """
    An asset group is defined by Asset queries, which this function can generate.
    Each query has a name (for the asset group it represents).
    These queries still need an executive call, like all(), count() or first().
    This function limits the assets to be queried to the current user's account,
    if the user is not an admin.
    Note: Make sure the current user has the "read" permission on their account (on GenericAsset.__class__?? See https://github.com/FlexMeasures/flexmeasures/issues/200) or is an admin.
    :param group_by_type: If True, groups will be made for assets with the same type. We prefer pluralised group names here. Asset types whose group names the dashboard would show alike share a group, which gets their IDs in its name if a custom group shows under that name, too: one with assets that the current user can see. Defaults to True.
    :param group_by_account: If True, groups will be made for assets within the same account. This makes sense for admins, as they can query across accounts.
    :param group_by_location: If True, groups will be made for assets at the same location. Naming of the location currently supports charge points (for EVSEs).
    :param custom_aggregate_type_groups: dict of asset type groupings (mapping group names to names of asset types). See also the setting FLEXMEASURES_ASSET_TYPE_GROUPS.
    """
    asset_queries = {}

    # 1. Custom asset groups by combinations of asset types
    asset_types_to_remove = []
    if custom_aggregate_type_groups:
        for asset_type_group_name, asset_types in custom_aggregate_type_groups.items():
            asset_queries[asset_type_group_name] = query_assets_by_type(asset_types)
            # Remember subgroups
            asset_types_to_remove += asset_types

    # 2. Include a group per asset type - using the pluralised asset type name
    if group_by_type:
        asset_queries.update(
            _asset_type_group_queries(asset_queries, asset_types_to_remove)
        )

    # 3. Include a group per account
    if group_by_account:
        account_group_queries, _ = get_account_group_queries()
        asset_queries.update(account_group_queries)

    # 4. Finally, we can group assets by location
    if group_by_location:
        asset_queries.update(get_location_queries())

    return asset_queries


def get_account_group_queries() -> tuple[dict[str, Select], dict[str, int]]:
    """Asset queries for the groups by organisation that the current user gets (see get_asset_group_queries), by group name, and the ID of the organisation that each group stands for.

    Admins get a group for each organisation that is no client of another organisation, and for each client of their own organisation.
    Consultants get a group for their own organisation and for each of its clients, at any depth.
    Everyone gets the group of public assets, which stands for no organisation.
    A group is named after its organisation, or after the ID of an organisation without a name: the name column allows NULL and defaults to an empty string, and a name may be only whitespace.
    The name made from the ID is not the name of another of these organisations, so the group takes the place of none of their groups.
    Organisations that the current user gets no group for have no say in it, so the name tells nothing of them.

    :returns: The asset query of each group, and the ID of the organisation of each group that stands for one, both by group name.
    """
    accounts: Sequence[Account] = []
    user_is_admin = user_has_admin_access(current_user, "read")
    if user_is_admin:
        # show all accounts that are not clients
        accounts = db.session.scalars(
            select(Account).filter(
                or_(
                    Account.consultancy_account_id == None,  # noqa E711
                    Account.consultancy_account_id == current_user.account_id,
                )
            )
        ).all()
    elif current_user.has_role("consultant"):
        # show only their account and all its client accounts, at any depth
        accounts = [
            current_user.account,
            *current_user.account.get_all_client_accounts(),
        ]
    names = {account.name for account in accounts if _is_name(account.name)}
    asset_queries: dict[str, Select] = {}
    account_ids: dict[str, int] = {}
    for account in accounts:
        group_name = (
            account.name
            if _is_name(account.name)
            else _numbered_if_in_use(f"Organisation {account.id}", names.__contains__)
        )
        account_ids[group_name] = account.id
        if user_is_admin:
            # if they are consultants, we query assets from all their clients
            asset_queries[group_name] = select(GenericAsset).filter(
                GenericAsset.account_id.in_(
                    [account.id] + [c.id for c in account.get_all_client_accounts()]
                )
            )
        else:
            asset_queries[group_name] = select(GenericAsset).filter_by(
                account_id=account.id
            )
    # Public assets have no account, and everyone can see them
    asset_queries["Public assets"] = select(GenericAsset).filter(
        GenericAsset.account_id.is_(None)
    )
    # Their group stands for no organisation, not even for one of that name.
    account_ids.pop("Public assets", None)
    return asset_queries, account_ids


def _asset_type_group_queries(
    custom_group_queries: dict[str, Select],
    names_of_covered_asset_types: Collection[str],
) -> dict[str, Select]:
    """Asset queries for the groups by asset type, by group name, for the asset types that no custom group covers.

    Asset types share a group, and groups get their names, as _group_asset_types tells.
    A custom group shows if it has assets that the current user can see: the dashboard leaves out a group without assets.
    Whether it has is queried for the custom groups under whose name a group by asset type would show, and for no others.
    """
    names_of_custom_groups: dict[str, list[str]] = {}
    for group_name in custom_group_queries:
        names_of_custom_groups.setdefault(_name_as_shown(group_name), []).append(
            group_name
        )

    def shows_custom_group(name_as_shown: str) -> bool:
        return any(
            db.session.scalar(select(custom_group_queries[group_name].exists()))
            for group_name in names_of_custom_groups.get(name_as_shown, [])
        )

    groups = _group_asset_types(
        {
            asset_type.id: asset_type.name
            for asset_type in db.session.scalars(select(GenericAssetType)).all()
            # Add asset type as a group if not already covered by custom group
            if asset_type.name not in names_of_covered_asset_types
        },
        shows_custom_group,
    )
    return {
        # By ID rather than by name, which an asset type may lack.
        group_name: potentially_limit_assets_query_to_accounts(
            select(GenericAsset).filter(
                GenericAsset.generic_asset_type_id.in_(asset_type_ids)
            )
        )
        for group_name, asset_type_ids in groups.items()
    }


def _group_asset_types(
    names_of_asset_types: dict[int, str | None],
    shows_custom_group: Callable[[str], bool],
) -> dict[str, list[int]]:
    """Group asset types, so that no two groups show under the same name, and none shows under the name of a custom group that shows.

    The result gives the IDs of the asset types of each group, by the name of the group, in the order of the lowest of these IDs.
    Groups are told apart by their names as the dashboard shows them (see _name_as_shown).
    Asset types whose pluralised names show alike share a group, which gets the pluralised name of the one with the lowest ID.
    If a custom group shows under that name, the group gets the IDs of its asset types added to its name.
    An asset type without a name gets a group of its own, which is named after its ID.
    A name made with IDs gets a number, too, if another group shows under it.

    :param names_of_asset_types: The name of each asset type to group, by its ID.
    :param shows_custom_group:   Tells whether a custom group shows under a name, given as the dashboard shows it.

    Example::

        >>> _group_asset_types({3: "batteries", 2: "Battery", 1: "wind"}, lambda name: False)
        {'wind': [1], 'Batteries': [2, 3]}
        >>> _group_asset_types({5: "solar panel", 4: "renewables", 1: "renewable", 2: None, 3: " "}, {"Renewables", "Asset type 3"}.__contains__)
        {'renewables (asset types 1, 4)': [1, 4], 'asset type 2': [2], 'asset type 3 (2)': [3], 'solar panels': [5]}
    """
    # Each group as the pluralised name that it would show under, which an asset type without a name lacks, and the IDs of its asset types.
    groups: list[tuple[str | None, list[int]]] = []
    # The asset types of the groups that have such a name, by that name as shown.
    asset_type_ids_by_name_as_shown: dict[str, list[int]] = {}
    for asset_type_id in sorted(names_of_asset_types):
        name = names_of_asset_types[asset_type_id]
        if not _is_name(name):
            groups.append((None, [asset_type_id]))
            continue
        plural = pluralize(name)
        name_as_shown = _name_as_shown(plural)
        if name_as_shown not in asset_type_ids_by_name_as_shown:
            asset_type_ids_by_name_as_shown[name_as_shown] = []
            groups.append((plural, asset_type_ids_by_name_as_shown[name_as_shown]))
        asset_type_ids_by_name_as_shown[name_as_shown].append(asset_type_id)

    # The names under which a group by asset type shows, or would show, if no custom group showed under them.
    names_as_shown = set(asset_type_ids_by_name_as_shown)

    def is_in_use(group_name: str) -> bool:
        name_as_shown = _name_as_shown(group_name)
        return name_as_shown in names_as_shown or shows_custom_group(name_as_shown)

    asset_type_ids_by_group_name: dict[str, list[int]] = {}
    for plural, asset_type_ids in groups:
        if plural is not None and not shows_custom_group(_name_as_shown(plural)):
            group_name = plural
        else:
            ids = ", ".join(str(asset_type_id) for asset_type_id in asset_type_ids)
            name_with_ids = f"asset type{'s' if len(asset_type_ids) > 1 else ''} {ids}"
            # No pluralised name ends as these names do, and no two of them hold the same IDs: checking them against the other groups by asset type is a safeguard.
            group_name = _numbered_if_in_use(
                name_with_ids if plural is None else f"{plural} ({name_with_ids})",
                is_in_use,
            )
            names_as_shown.add(_name_as_shown(group_name))
        asset_type_ids_by_group_name[group_name] = asset_type_ids
    return asset_type_ids_by_group_name


def _name_as_shown(group_name: str) -> str:
    r"""The name of a group by asset type as the dashboard shows it: with a capital first letter, and with whitespace collapsed, as a browser does.

    A browser collapses spaces, tabs and line breaks, which is all that CSS counts as white space in a document: it leaves a form feed or a non-breaking space as it is.
    The capital goes to the first character, also when that is a space, which a browser then leaves out: such a name shows without a capital.

    Example::

        >>> _name_as_shown("heat \t\r\n pumps ")
        'Heat pumps'
        >>> _name_as_shown(" heat pumps")
        'heat pumps'
        >>> _name_as_shown("\xa0heat\x0cpumps\xa0")
        '\xa0heat\x0cpumps\xa0'
        >>> _name_as_shown("")
        ''
    """
    capitalized = capitalize(group_name) if group_name else ""
    return re.sub(r"[ \t\n\r]+", " ", capitalized).strip(" ")


def _is_name(name: str | None) -> bool:
    """Whether this is a name to show: not NULL, and not empty or only whitespace.

    Example::

        >>> [_is_name(name) for name in ("solar", " ", "", None)]
        [True, False, False, False]
    """
    return bool((name or "").strip())


def _numbered_if_in_use(name: str, is_in_use: Callable[[str], bool]) -> str:
    """Add a number to a name that is in use, so that it no longer is.

    Example::

        >>> _numbered_if_in_use("Organisation 7", {"Organisation 1"}.__contains__)
        'Organisation 7'
        >>> _numbered_if_in_use("Organisation 7", {"Organisation 7", "Organisation 7 (2)"}.__contains__)
        'Organisation 7 (3)'
    """
    numbered_name = name
    number = 1
    while is_in_use(numbered_name):
        number += 1
        numbered_name = f"{name} ({number})"
    return numbered_name


def query_assets_by_search_terms(
    search_terms: list[str] | None,
    filter_statement: bool = True,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> Select:
    """Build an asset query with optional search terms and deterministic ordering.

    Append ascending asset ID as a tie-breaker when sorting by a supported field;
    order by ascending asset ID if either sorting argument is omitted or ``sort_by`` is unsupported.
    This gives a total order for stable LIMIT/OFFSET pagination while the result set is unchanged.

    :param search_terms:     Terms matched against asset names, asset types, account names, or numeric asset ID prefixes; None disables searching.
    :param filter_statement: Additional filter applied to the selected assets.
    :param sort_by:          Sort field: ``id``, ``name``, ``owner``, or ``asset_type``.
    :param sort_dir:         Sort direction: ``asc`` or ``desc``.
    :returns:                A SQLAlchemy ``Select`` statement with deterministic ordering.
    """
    select_statement = select(GenericAsset)

    # Sorting by "owner" uses a correlated scalar subquery (rather than a join)
    # so it doesn't change the query's FROM clause, which filter_assets_under_root
    # relies on being just the (aliased) GenericAsset table.
    account_name_subquery = (
        select(Account.name)
        .where(Account.id == GenericAsset.account_id)
        .correlate(GenericAsset)
        .scalar_subquery()
    )
    asset_type_name = (
        select(GenericAssetType.name)
        .where(GenericAssetType.id == GenericAsset.generic_asset_type_id)
        .correlate(GenericAsset)
        .scalar_subquery()
    )
    valid_sort_columns = {
        "id": GenericAsset.id,
        "name": GenericAsset.name,
        "owner": account_name_subquery,
        "asset_type": asset_type_name,
    }

    # Initialize base query
    query = select_statement

    def asset_term_filters(term: str, include_account: bool = True):
        filters = [
            GenericAsset.name.ilike(f"%{term}%"),
            asset_type_name.ilike(f"%{term}%"),
        ]
        if include_account:
            filters.append(Account.name.ilike(f"%{term}%"))
        if term.isdecimal():
            filters.append(id_prefix_filter(GenericAsset.id, term))
        return or_(*filters)

    if search_terms is not None:
        private_select_statement = select_statement.join(
            Account, Account.id == GenericAsset.account_id
        )
        private_filter_statement = filter_statement & and_(
            *(asset_term_filters(term) for term in search_terms)
        )
        public_select_statement = select_statement
        public_filter_statement = (
            filter_statement
            & GenericAsset.account_id.is_(None)
            & and_(
                *(
                    asset_term_filters(term, include_account=False)
                    for term in search_terms
                )
            )
        )

        # Combine private and public queries
        subquery = union_all(
            private_select_statement.where(private_filter_statement),
            public_select_statement.where(public_filter_statement),
        ).subquery()

        asset_alias = aliased(GenericAsset, subquery)
        query = select(asset_alias)

        # Ordering must be applied to the outer query, not to the individual
        # UNION ALL members: ORDER BY on a union member isn't guaranteed to
        # survive in the combined result.
        if sort_by is not None and sort_dir is not None:
            if sort_by == "owner":
                order_by_column = (
                    select(Account.name)
                    .where(Account.id == asset_alias.account_id)
                    .correlate(asset_alias)
                    .scalar_subquery()
                )
            elif sort_by == "asset_type":
                order_by_column = (
                    select(GenericAssetType.name)
                    .where(GenericAssetType.id == asset_alias.generic_asset_type_id)
                    .correlate(asset_alias)
                    .scalar_subquery()
                )
            elif sort_by in valid_sort_columns:
                order_by_column = getattr(asset_alias, sort_by)
            else:
                order_by_column = None
            if order_by_column is not None:
                query = query.order_by(
                    (
                        order_by_column.asc()
                        if sort_dir == "asc"
                        else order_by_column.desc()
                    ),
                    asset_alias.id,
                )
            else:
                query = query.order_by(asset_alias.id)
        else:
            query = query.order_by(asset_alias.id)

    else:
        query = query.where(filter_statement)

        if sort_by is not None and sort_dir is not None:
            if sort_by in valid_sort_columns:
                order_by_clause = (
                    valid_sort_columns[sort_by].asc()
                    if sort_dir == "asc"
                    else valid_sort_columns[sort_by].desc()
                )
                query = query.order_by(
                    order_by_clause,
                    GenericAsset.id,
                )
            else:
                query = query.order_by(GenericAsset.id)
        else:
            query = query.order_by(GenericAsset.id)
    return query


def descendants_cte(root_asset_id: int, max_depth: int | None):
    """
    Build a recursive Common Table Expression (CTE) selecting all descendant assets of a given root asset.

    This CTE walks the asset hierarchy by repeatedly following ``parent_asset_id`` relationships, starting from the given root asset.
    The result includes the root asset itself and all of its descendants up to a given depth.

    \b
    Use cases:
    -   Server-side filtering of asset subtrees
    -   Efficient hierarchical queries without Python-side traversal
    -   Combining hierarchy constraints with search, sorting, or pagination

    :param root_asset_id:   ID of the asset that acts as the root of the subtree.
    :param max_depth:       How many levels below the root to include, or None for all of them.
    :returns:               A recursive SQLAlchemy CTE yielding asset IDs and parent IDs for the entire subtree.
    """
    asset = GenericAsset.__table__

    # Anchor (level 0)
    cte = (
        select(asset.c.id, asset.c.parent_asset_id, literal(0).label("level"))
        .where(
            asset.c.id == root_asset_id
            if root_asset_id is not None
            else asset.c.parent_asset_id.is_(None)
        )
        .cte(name="asset_tree", recursive=True)
    )

    # Recursion
    asset_alias = asset.alias()

    q = select(
        asset_alias.c.id,
        asset_alias.c.parent_asset_id,
        (cte.c.level + 1).label("level"),
    ).where(asset_alias.c.parent_asset_id == cte.c.id)
    if isinstance(max_depth, int):
        q = q.filter(cte.c.level < max_depth)
    cte = cte.union_all(q)

    return cte


def filter_assets_under_root(
    query: Select, root_asset: GenericAsset, max_depth: int
) -> Select:
    """
    Restrict an asset query to a specific asset subtree to a certain depth.

    This function joins the given query against a recursive CTE so that
    only assets that are descendants of the specified root asset
    (including the root itself) are returned.

    \b
    Characteristics:
    -   Fully server-side
    -   Supports arbitrary hierarchy depth
    -   Compatible with sorting, pagination, and additional filters

    :param query:
        A SQLAlchemy ``Select`` statement selecting from ``GenericAsset``.
    :param root_asset_id:
        Asset whose descendants should be included.
    :returns:
        A modified ``Select`` statement scoped to the specified asset subtree.
    """
    root_asset_id = None
    if isinstance(root_asset, GenericAsset):
        root_asset_id = root_asset.id

    tree = descendants_cte(root_asset_id=root_asset_id, max_depth=max_depth)

    # use the query's FROM element, which is GenericAsset or anon_1 (after the join for search terms)
    from_ = query.get_final_froms()[0]

    return query.join(tree, from_.c.id == tree.c.id)
