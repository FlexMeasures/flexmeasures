"""Solver-agnostic preparation of the device scheduler's inputs.

:func:`flexmeasures.data.models.planning.linear_optimization.device_scheduler` (Pyomo) and
:func:`flexmeasures.data.models.planning.highspy_optimization.device_scheduler_highspy` (direct HiGHS)
build the same mathematical model in two very different representations,
so the model construction itself is necessarily written twice.
Everything *around* it is not:
normalising arguments, resolving stock groups, converting legacy commitments, deriving Big-Ms,
and turning solver output back into schedules and costs is plain pandas/numpy work with no solver in it.

Keeping that work here means the two backends cannot drift apart on input handling —
only on the model, which is what the equivalence tests in ``tests/test_highspy_equivalence.py`` compare.
It also gives both backends a single place to grow support for a new scheduling feature's *inputs*.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from functools import cached_property
from typing import NamedTuple, TypedDict

import numpy as np
import pandas as pd
from flask import current_app
from pandas.tseries.frequencies import to_offset

from flexmeasures.data.models.planning import (
    Commitment,
    FlowCommitment,
    StockCommitment,
)
from flexmeasures.data.models.planning.utils import initialize_df, initialize_series
from flexmeasures.utils.job_utils import solver_time_limit

infinity = float("inf")


def validate_highs_options(options: dict) -> None:
    """Raise if HiGHS would refuse any of these options.

    Pyomo's appsi_highs interface applies solver options without checking HiGHS' return status,
    so an unknown name, an invalid value, or a feature missing from the installed HiGHS build is otherwise ignored without a word.
    That silently turns a mis-typed option into a no-op, and a benchmark of it into a false negative.
    Probing a throwaway Highs instance surfaces the rejection instead.
    """
    try:
        import highspy
    except ImportError:
        # Solver named "*highs*" but highspy absent: let the solver interface complain.
        return

    probe = highspy.Highs()
    probe.setOptionValue("output_flag", False)
    rejected = [
        f"{name}={value!r}"
        for name, value in options.items()
        if probe.setOptionValue(name, value) != highspy.HighsStatus.kOk
    ]
    if rejected:
        raise ValueError(
            f"HiGHS rejected these FLEXMEASURES_LP_SOLVER_OPTIONS: {', '.join(rejected)}."
            " The option name may be unknown, the value invalid, or the feature absent"
            " from this HiGHS build. For example, the HiPO solver (solver='hipo') needs"
            " a HiGHS built against BLAS and METIS, which the pip-installed highspy is not."
        )

    if "threads" in options or "parallel" in options:
        current_app.logger.warning(
            "FLEXMEASURES_LP_SOLVER_OPTIONS sets 'threads' and/or 'parallel'. HiGHS"
            " initializes its thread scheduler once per process, so inside a long-lived"
            " worker only the first solve honours these; later solves fail with 'global"
            " scheduler has already been initialized' and yield no schedule."
        )


def time_limit_warning(results) -> str:
    """The warning for a schedule the solver cut short at its time limit, saying how far from optimal it may be, where the solver says so.

    Reads the bounds on the costs from ``results.problem`` (Pyomo's ``SolverResults``, or the ``highspy`` backend's stand-in).
    """
    warning = "The solver reached its time limit, so the schedule is the best one it found in time, which it did not prove optimal"
    try:
        lower = float(results.problem.lower_bound)
        upper = float(results.problem.upper_bound)
    except (AttributeError, IndexError, TypeError, ValueError):
        return warning + "."
    if not (np.isfinite(lower) and np.isfinite(upper)):
        return warning + "."
    gap = max(upper - lower, 0.0)
    return (
        warning
        + f": its costs ({upper:.6g}) may be up to {gap:.6g} above the best possible."
    )


def solver_options(solver_name: str) -> dict:
    """The solver options to apply, for the given solver.

    HiGHS (whether reached through Pyomo as ``appsi_highs`` or directly as ``highspy`` -- both match on "highs")
    gets a tight-tolerance profile,
    so the two backends cannot disagree on tolerances and silently produce different schedules.
    Operator-configured options are applied last, so they win,
    except that within a job, HiGHS stops before the job times out (see :func:`~flexmeasures.utils.job_utils.solver_time_limit`), whatever time limit is configured.
    """
    is_highs = "highs" in solver_name.lower()

    profile = {}
    if is_highs:
        profile = {
            "mip_rel_gap": "0",
            "mip_abs_gap": "0",
            "primal_feasibility_tolerance": "1e-9",
            "dual_feasibility_tolerance": "1e-9",
            "mip_feasibility_tolerance": "1e-9",
            # ZI round turns the root LP solution into an integral one cheaply.
            # In our models the LP relaxation is often already optimal up to its binary sign variables,
            # but with a zero MIP gap HiGHS then spends most of its time on cutting planes and sub-MIP heuristics to find that integral solution.
            # With this heuristic on, it finds it right away: the same optimal objective, in a fraction of the time.
            # The advantage grows with the number of devices (e.g. 11.7s to 0.2s for 16 batteries over 24 hours).
            "mip_heuristic_run_zi_round": "true",
        }
        # HiGHS writes its log straight to the console, bypassing our loggers,
        # so only let it through when debugging.
        # The app logger's level reflects LOGGING_LEVEL, whether that was configured as a name (e.g. "INFO") or a number (e.g. logging.INFO).
        if current_app.logger.getEffectiveLevel() > logging.DEBUG:
            profile["output_flag"] = "false"

    configured_options = current_app.config.get("FLEXMEASURES_LP_SOLVER_OPTIONS") or {}
    if configured_options and is_highs:
        validate_highs_options(configured_options)
    profile.update(configured_options)
    if is_highs:
        time_limit = solver_time_limit()
        if time_limit is not None:
            configured_limit = profile.get("time_limit")
            profile["time_limit"] = (
                time_limit
                if configured_limit is None
                else min(float(configured_limit), time_limit)
            )
    return profile


PRICE_COLUMNS = ("upwards deviation price", "downwards deviation price")

# What the model builders read of one sub-commitment, gathered once rather than read back off its frame.
# :func:`convert_commitments_to_subcommitments` gathers these while splitting,
# and :func:`_header_from_frame` takes the same keys from a sub-commitment frame.
# A missing column and a missing value both come back as ``None``.
# The keys are spelled as the commitment columns they come from, hence the functional syntax.
SubCommitmentHeader = TypedDict(
    "SubCommitmentHeader",
    {
        # The commitment's name and class (FlowCommitment or StockCommitment), constant down the commitment.
        "name": object,
        "class": type,
        # The commodity of the sub-commitment's first row.
        # A commitment may map its devices to different commodities, so this can differ between the sub-commitments of one commitment.
        "commodity": object,
        # The stock group a stock commitment binds.
        "stock": object,
        # The device (or collection of devices) in each row, or None for an EMS-level commitment.
        "device": "np.ndarray | None",
        # The device group label in each row, or None when the commitment declares no device groups, which "has_device_group" tells.
        "device_group": "np.ndarray | None",
        "has_device_group": bool,
        # The share of each device's flow that counts, by device index, or None when every device counts in full.
        "device_share": "dict[int, float] | None",
        # The deviation prices this sub-commitment carries: each half of a two-sided group carries only its own direction's price.
        "upwards deviation price": object,
        "downwards deviation price": object,
        # Which of PRICE_COLUMNS the sub-commitment carries, which is what sets its row bounds.
        "price columns": "tuple[str, ...]",
        # Every row, as (time step indices, quantities).
        "rows": "tuple[np.ndarray, np.ndarray]",
        # The rows a model builder binds, as (quantities, time step indices, lb, ub).
        # A NaN or -inf quantity deactivates the commitment at that time step, the way the Pyomo Param's -inf does.
        "active rows": "tuple[np.ndarray, np.ndarray, float, float]",
    },
)


def _row_bounds(price_columns: tuple[str, ...]) -> tuple[float, float]:
    """The bounds on a sub-commitment's rows: lb is 0 iff it prices upwards deviations, and ub is 0 iff it prices downwards deviations."""
    lb = 0.0 if "upwards deviation price" in price_columns else -infinity
    ub = 0.0 if "downwards deviation price" in price_columns else infinity
    return lb, ub


def _active_rows(
    j_values: np.ndarray, quantity_values: np.ndarray, price_columns: tuple[str, ...]
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """The ``"active rows"`` of a :class:`SubCommitmentHeader`: those whose quantity is neither NaN nor -inf, with the row bounds."""
    active = ~(np.isnan(quantity_values) | (quantity_values == -infinity))
    return (quantity_values[active], j_values[active], *_row_bounds(price_columns))


def _first_value(values: np.ndarray | None, positions: np.ndarray) -> object:
    """The value at a group's first row, or None when the column is absent or the value is missing."""
    if values is None:
        return None
    value = values[positions[0]]
    return None if _is_missing(value) else value


class SubCommitmentFrames(Sequence):
    """The sub-commitment frames, each built the first time it is asked for.

    Splitting a commitment produces one sub-commitment per group,
    and a group is usually a single time step,
    so a schedule can hold thousands of one-row frames.
    The HiGHS backend works entirely from the headers gathered during the split and never looks at them;
    the Pyomo backend uses them throughout.
    Building them all up front therefore cost more than the rest of the split put together,
    and for the default backend it bought nothing.

    Each entry knows the frame it came from, the row positions of its group,
    the price column its half of a two-sided group drops,
    and, for a sub-commitment that carries a merged group (see :func:`merge_interchangeable_subcommitments`),
    the prices it carries in place of its own.
    """

    def __init__(self, specs: list[tuple]):
        self._specs = specs
        self._frames: dict[int, pd.DataFrame] = {}

    def __len__(self) -> int:
        return len(self._specs)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        frame = self._frames.get(index)
        if frame is None:
            source, positions, dropped_column, *rest = self._specs[index]
            frame = source.iloc[positions]
            if dropped_column is not None:
                frame = frame.drop(columns=dropped_column)
            prices = rest[0] if rest else None
            if prices:
                frame = frame.copy()
                for column, price in prices.items():
                    if column in frame.columns:
                        frame[column] = price
            self._frames[index] = frame
        return frame

    def select(self, kept: list[int], prices: dict[int, dict]) -> SubCommitmentFrames:
        """The sub-commitments at ``kept``, in that order, with ``prices`` set on those (by new index) that carry a merged group."""
        return SubCommitmentFrames(
            [
                (*self._specs[c][:3], prices.get(new_index))
                for new_index, c in enumerate(kept)
            ]
        )


def convert_commitments_to_subcommitments(
    dfs: list[pd.DataFrame],
) -> tuple[SubCommitmentFrames, dict[int, int], list[SubCommitmentHeader]]:
    """Transform commitments, each specifying a group for each time step, to sub-commitments, one per group.

    'Groups' are a commitment concept (grouping time slots of a commitment),
    making it possible that deviations/breaches can be accounted for properly within this group (e.g. highest breach per calendar month defines the penalty).
    Here, we define sub-commitments, by separating commitments by group and by direction of deviation (up, down).

    We also enumerate the time steps in a new column "j".

    For example, given contracts A and B (represented by 2 DataFrames), each with 3 groups,
    we return (sub)commitments A1, A2, A3, B1, B2 and B3,
    where A,B,C is the enumerated contract and 1,2,3 is the enumerated group.

    Along with the sub-commitments, we return each one's :class:`SubCommitmentHeader`.
    """
    commitment_mapping = {}
    sub_commitments = []
    # The headers, gathered here rather than read back from every sub-commitment:
    # a commitment is split into one sub-commitment per group, and each time step is often its own group,
    # so reading them afterwards costs a frame lookup per time step per commitment instead of one per commitment.
    headers: list[SubCommitmentHeader] = []
    for c, df in enumerate(dfs):
        # Make sure each commitment has "device" (default NaN) and "class" (default FlowCommitment) columns
        if "device" not in df.columns:
            df["device"] = np.nan
        if "class" not in df.columns:
            df["class"] = FlowCommitment

        df["j"] = range(len(df.index))

        # Group rows by the "group" column in order of first appearance (like pd.unique),
        # in a single pass rather than by filtering the DataFrame once per group
        # (which would scale quadratically with the number of time steps, as each time step often forms its own group).
        group_column = df["group"]
        # The frame the groupby would have handed out, minus the column it grouped on.
        without_group = df.drop(columns=["group"])
        grouped = without_group.groupby(group_column, sort=False)

        # Catch non-uniqueness (vectorized across all groups)
        if (grouped["upwards deviation price"].nunique(dropna=False) > 1).any():
            raise ValueError(
                "Commitment groups cannot have non-unique upwards deviation prices."
            )
        if (grouped["downwards deviation price"].nunique(dropna=False) > 1).any():
            raise ValueError(
                "Commitment groups cannot have non-unique downwards deviation prices."
            )

        # Constant down the whole commitment, so read once here.
        # The commodity is not: a commitment may map its devices to different commodities, so it is read per group below.
        shared = {
            column: (
                None
                if df.empty
                or column not in df.columns
                or _is_missing(df[column].iloc[0])
                else df[column].iloc[0]
            )
            for column in ("name", "class", "stock", "device_share")
        }
        shared["class"] = shared["class"] or FlowCommitment
        # Prices are constant within a group (checked just above),
        # so one vectorized aggregation gives every group's price at once.
        up_by_group = grouped["upwards deviation price"].first()
        down_by_group = grouped["downwards deviation price"].first()

        # The columns read per group, read once per commitment and sliced per group below,
        # rather than read back off every sub-commitment.
        commodity_values = (
            df["commodity"].to_numpy() if "commodity" in df.columns else None
        )
        device_values = df["device"].to_numpy() if "device" in df.columns else None
        device_group_values = (
            df["device_group"].to_numpy() if "device_group" in df.columns else None
        )
        quantity_values = df["quantity"].to_numpy(dtype=float)
        j_values = df["j"].to_numpy(dtype=np.int64)
        group_positions = grouped.indices

        for group_key in pd.unique(group_column):
            positions = group_positions[group_key]
            up_price = up_by_group.get(group_key)
            down_price = down_by_group.get(group_key)
            group_header = {
                **shared,
                "commodity": _first_value(commodity_values, positions),
                "device": (None if device_values is None else device_values[positions]),
                "device_group": (
                    None
                    if device_values is None or device_group_values is None
                    else device_group_values[positions]
                ),
                "has_device_group": device_group_values is not None,
                "upwards deviation price": None if _is_missing(up_price) else up_price,
                "downwards deviation price": (
                    None if _is_missing(down_price) else down_price
                ),
                "rows": (j_values[positions], quantity_values[positions]),
            }
            if len(positions) == 1:
                halves = [(None, PRICE_COLUMNS)]
            else:
                # Each half keeps only its own direction's price.
                halves = [
                    ("upwards deviation price", ("downwards deviation price",)),
                    ("downwards deviation price", ("upwards deviation price",)),
                ]
            for dropped_column, price_columns in halves:
                commitment_mapping[len(sub_commitments)] = c
                sub_commitments.append((without_group, positions, dropped_column))
                header = {
                    **group_header,
                    "price columns": price_columns,
                    "active rows": _active_rows(
                        j_values[positions], quantity_values[positions], price_columns
                    ),
                }
                if dropped_column is not None:
                    header[dropped_column] = None
                headers.append(header)
    return SubCommitmentFrames(sub_commitments), commitment_mapping, headers


def deviation_price(commitment: pd.DataFrame, column: str) -> float:
    """The single deviation price that the optimizers apply to a commitment, for the given price column.

    A commitment carries one pair of deviation variables, priced by one pair of prices,
    so the price in its first row stands for the whole commitment.
    ``convert_commitments_to_subcommitments`` guarantees that is well defined, by rejecting a group whose prices differ per row.
    A missing column, or a missing price, means no price at all.
    """
    if column not in commitment.columns:
        return 0.0
    price = commitment[column].iloc[0]
    if pd.isna(price):
        return 0.0
    return float(price)


def header_price(header: SubCommitmentHeader, column: str) -> float:
    """:func:`deviation_price`, read off a sub-commitment's constant columns (see :func:`convert_commitments_to_subcommitments`) rather than its frame."""
    price = header.get(column)
    if price is None or pd.isna(price):
        return 0.0
    return float(price)


def _first_row_value(commitment: pd.DataFrame, column: str) -> object:
    """The value in a sub-commitment frame's first row, or None when the column is absent or the value is missing."""
    if commitment.empty or column not in commitment.columns:
        return None
    return _first_value(commitment[column].to_numpy(), np.array([0]))


def _header_from_frame(commitment: pd.DataFrame) -> SubCommitmentHeader:
    """The :class:`SubCommitmentHeader` of a sub-commitment frame.

    :func:`convert_commitments_to_subcommitments` gathers these while splitting;
    this is for callers that hand over the frames themselves.
    """
    price_columns = tuple(
        column for column in PRICE_COLUMNS if column in commitment.columns
    )
    j_values = commitment["j"].to_numpy(dtype=np.int64)
    quantity_values = commitment["quantity"].to_numpy(dtype=float)
    has_device = "device" in commitment.columns
    has_device_group = "device_group" in commitment.columns
    return {
        "name": _first_row_value(commitment, "name"),
        "class": _first_row_value(commitment, "class") or FlowCommitment,
        "commodity": _first_row_value(commitment, "commodity"),
        "stock": _first_row_value(commitment, "stock"),
        "device_share": _first_row_value(commitment, "device_share"),
        "device": commitment["device"].to_numpy() if has_device else None,
        "device_group": (
            commitment["device_group"].to_numpy()
            if has_device and has_device_group
            else None
        ),
        "has_device_group": has_device_group,
        "upwards deviation price": _first_row_value(
            commitment, "upwards deviation price"
        ),
        "downwards deviation price": _first_row_value(
            commitment, "downwards deviation price"
        ),
        "price columns": price_columns,
        "rows": (j_values, quantity_values),
        "active rows": _active_rows(j_values, quantity_values, price_columns),
    }


def _subcommitment_shape(header: SubCommitmentHeader, scope: dict) -> tuple:
    """What makes two sub-commitments impose the identical constraint.

    A sub-commitment contributes ``quantity[j] + downwards + upwards - (the scoped flow at j)``, bounded below by zero where it carries an upwards price and above by zero where it carries a downwards price.
    So two sub-commitments constrain the solver identically when they agree on all of: which prices they carry (that is what sets the bounds), what they bind (flow or stock, and for a stock which stock), the devices they are scoped to (and the share of each that counts), and their quantity at every time step they cover.
    They may still differ in the *level* of those prices, which is the whole point: that is what distinguishes the commitments while leaving their constraints interchangeable.
    The commodity is part of the shape too, since costs are reported per commodity off the sub-commitment that carried them.

    Read off the sub-commitment's constant columns and row arrays, gathered while splitting:
    a group is usually a single time step, so reading them off every one-row frame again cost a few pandas lookups per time step per commitment.
    """
    j_values, quantity_values = header["rows"]
    quantities = tuple(
        (int(j), None if np.isnan(q) else float(q))
        for j, q in zip(j_values.tolist(), quantity_values.tolist())
    )
    stock = header["stock"]
    return (
        header["class"],
        header["price columns"],
        None if stock is None else int(stock),
        header["commodity"],
        quantities,
        frozenset(
            (label, frozenset(devices))
            for label, devices in sorted(scope.items(), key=repr)
        ),
        frozenset((header.get("device_share") or {}).items()),
    )


def interchangeable_subcommitments(
    commitments: Sequence[pd.DataFrame],
    device_group_lookup: dict[int, dict],
    headers: list[SubCommitmentHeader] | None = None,
) -> list[list[int]]:
    """Sub-commitments that impose the identical constraint, grouped, singletons dropped.

    Such sub-commitments pin the same deviation in any bounded solution, because their constraints say the same thing,
    so one of them can carry the group: the duplicates add a variable pair and a constraint row each without adding any information.
    Replacing a group by one sub-commitment carrying the summed prices is what lets a commitment that is not convex on its own be priced
    against a partner that more than compensates, since there is then one deviation to inflate rather than one each (GH#2534).

    :param headers: the sub-commitments' constant columns, as :func:`convert_commitments_to_subcommitments` returns them;
                    read off the frames when not given.
    """
    if headers is None:
        headers = [_header_from_frame(commitment) for commitment in commitments]
    groups: dict[tuple, list[int]] = {}
    for c, header in enumerate(headers):
        shape = _subcommitment_shape(header, device_group_lookup.get(c, {}))
        groups.setdefault(shape, []).append(c)
    return [members for members in groups.values() if len(members) > 1]


def _merge_interchangeable(
    commitments: Sequence[pd.DataFrame],
    headers: list[SubCommitmentHeader],
    commitment_mapping: dict[int, int],
    device_group_lookup: dict[int, dict],
    worth_merging,
) -> tuple[
    Sequence[pd.DataFrame],
    list[SubCommitmentHeader],
    dict[int, int],
    dict[int, dict],
    dict[int, list[tuple]],
]:
    """:func:`merge_interchangeable_subcommitments`, on the sub-commitments' constant columns.

    Returns the merged headers as well, aligned with the merged sub-commitments.
    A :class:`SubCommitmentFrames` stays lazy: the sub-commitment carrying a merged group is only built, with its summed prices, when asked for.
    """
    groups = [
        members
        for members in interchangeable_subcommitments(
            commitments, device_group_lookup, headers=headers
        )
        if worth_merging(members)
    ]
    if not groups:
        return commitments, headers, commitment_mapping, device_group_lookup, {}

    absorbed = {member for members in groups for member in members[1:]}
    leaders = {members[0]: members for members in groups}

    kept: list[int] = []
    summed_prices: dict[int, dict] = {}
    merged_headers: list[SubCommitmentHeader] = []
    merged_mapping: dict[int, int] = {}
    merged_lookup: dict[int, dict] = {}
    merged_constituents: dict[int, list[tuple]] = {}
    for c, header in enumerate(headers):
        if c in absorbed:
            continue
        new_index = len(kept)
        kept.append(c)
        members = leaders.get(c)
        if members is None:
            merged_headers.append(header)
        else:
            summed = {
                column: sum(header_price(headers[member], column) for member in members)
                for column in header["price columns"]
            }
            summed_prices[new_index] = summed
            merged_headers.append({**header, **summed})
            merged_constituents[new_index] = [
                (
                    commitment_mapping[member],
                    header_price(headers[member], PRICE_COLUMNS[0]),
                    header_price(headers[member], PRICE_COLUMNS[1]),
                )
                for member in members
            ]
        merged_mapping[new_index] = commitment_mapping[c]
        merged_lookup[new_index] = device_group_lookup.get(c, {})

    if isinstance(commitments, SubCommitmentFrames):
        merged = commitments.select(kept, summed_prices)
    else:
        merged = []
        for new_index, c in enumerate(kept):
            commitment = commitments[c]
            if new_index in summed_prices:
                commitment = commitment.copy()
                for column, price in summed_prices[new_index].items():
                    commitment[column] = price
            merged.append(commitment)
    return merged, merged_headers, merged_mapping, merged_lookup, merged_constituents


def merge_interchangeable_subcommitments(
    commitments: Sequence[pd.DataFrame],
    commitment_mapping: dict[int, int],
    device_group_lookup: dict[int, dict],
    worth_merging,
) -> tuple[
    Sequence[pd.DataFrame], dict[int, int], dict[int, dict], dict[int, list[tuple]]
]:
    """Replace each group of interchangeable sub-commitments that ``worth_merging`` selects by one carrying their summed prices.

    The duplicates say nothing the first one does not, so the merged sub-commitment constrains the solver exactly as the group did,
    with one pair of deviation variables and one constraint row in place of one each.
    What the group's members do *not* share is the level of their prices, so the merged sub-commitment is priced on their sum,
    and each member's own prices are recorded against it so that its share of the cost can be worked out again after the solve.

    :param worth_merging: called with a group's member indices; a group it rejects is left alone, so a problem that gains nothing keeps its model unchanged.
    :returns: the sub-commitments, their mapping back to the original commitments, their device-group lookup, and, per merged index, the ``(original index, upwards price, downwards price)`` of each member.
    """
    headers = [_header_from_frame(commitment) for commitment in commitments]
    (
        merged,
        _,
        merged_mapping,
        merged_lookup,
        merged_constituents,
    ) = _merge_interchangeable(
        commitments,
        headers,
        commitment_mapping,
        device_group_lookup,
        worth_merging,
    )
    return merged, merged_mapping, merged_lookup, merged_constituents


def _is_missing(value) -> bool:
    """Whether ``value`` is missing, in the sense ``DataFrame.dropna`` uses.

    A commitment's "device" column may hold a collection of device indices, which ``pd.isna`` would answer element-wise;
    such a value is never missing.
    """
    if isinstance(value, (list, tuple, set, np.ndarray)):
        return False
    return bool(pd.isna(value))


def loss_coefficients(efficiency: float) -> tuple[float, float]:
    """Coefficients (a, b) of one step of the stock recursion, for `how="linear"`.

    stock[j] = a * stock[j-1] + b * change[j]

    Mirrors :func:`apply_stock_changes_and_losses`, which we cannot call here because it expects numbers,
    while `change[j]` may be a Pyomo expression.
    """
    if efficiency == 1:
        return 1.0, 1.0
    return efficiency, (efficiency - 1) / math.log(efficiency)


def _column(df: pd.DataFrame, name: str) -> np.ndarray:
    """Return a DataFrame column as a float array (NaN featuring as np.nan)."""
    return df[name].astype(float).to_numpy()


def _column_or_default(df: pd.DataFrame, name: str, default: float) -> np.ndarray:
    """Return a DataFrame column as a float array, with missing column or NaN values replaced by a default.

    Mirrors e.g. ``device_efficiency`` in the Pyomo implementation
    ("assume perfect efficiency if no efficiency information is available").
    """
    if name not in df.columns:
        return np.full(len(df), float(default))
    values = df[name].astype(float).to_numpy()
    return np.where(np.isnan(values), float(default), values)


def loss_coefficient_arrays(efficiency: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized version of :func:`loss_coefficients`.

    stock[j] = a[j] * stock[j-1] + b[j] * change[j]
    """
    if np.any((efficiency != 1) & (efficiency <= 0)):
        # Mirror math.log raising on non-positive efficiencies
        raise ValueError("math domain error")
    a = efficiency.astype(float)
    b = np.ones_like(a)
    mask = a != 1
    b[mask] = (a[mask] - 1) / np.log(a[mask])
    return a, b


class PowerBand(NamedTuple):
    """One operation mode of a device, as the device scheduler sees it: a signed power band, and what holds only while the device runs in it.

    The power is in flow units (e.g. MW), positive for consumption.
    An efficiency left at None is the device's own ("derivative up efficiency" or "derivative down efficiency").
    """

    min: float
    max: float

    #: Conversion efficiency of flow into the device (stock increase : flow in), constant or one value per time step.
    up_efficiency: float | Sequence[float] | None = None

    #: Conversion efficiency of flow out of the device (flow out : stock decrease), constant or one value per time step.
    down_efficiency: float | Sequence[float] | None = None

    @property
    def has_own_efficiency(self) -> bool:
        return self.up_efficiency is not None or self.down_efficiency is not None


def resolve_band_efficiencies(
    bands: Sequence[PowerBand], up_efficiency: np.ndarray, down_efficiency: np.ndarray
) -> list[PowerBand]:
    """The bands with both efficiencies filled in, as one value per time step, taking the device's own where a band states none.

    :raises ValueError: When a band's efficiency makes no sense for the direction(s) the band can flow in,
                        or does not have one value per time step.
    """

    def resolve(own, device_level: np.ndarray) -> np.ndarray:
        values = device_level if own is None else np.asarray(own, dtype=float)
        if values.ndim and values.shape != device_level.shape:
            raise ValueError(
                f"An operation mode's efficiency has {len(values)} values, for {len(device_level)} time steps."
            )
        return np.broadcast_to(values, device_level.shape)

    resolved = []
    for band in bands:
        band = band._replace(
            up_efficiency=resolve(band.up_efficiency, up_efficiency),
            down_efficiency=resolve(band.down_efficiency, down_efficiency),
        )
        if band.max > 0 and not (band.up_efficiency >= 0).all():
            raise ValueError(
                "The charging efficiency of an operation mode cannot be negative."
            )
        if band.min < 0 and not (band.down_efficiency > 0).all():
            raise ValueError(
                "The discharging efficiency of an operation mode must be positive."
            )
        resolved.append(band)
    return resolved


def banded_stock_change_interval(
    bands: Sequence[PowerBand], flow_lower: np.ndarray, flow_upper: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """The least and the greatest stock change of a device whose bands convert at their own (resolved) efficiencies.

    Takes the device's flow to lie between ``flow_lower`` and ``flow_upper``, and within one of its bands.
    Where no band fits in between, nothing is claimed: the interval is unbounded.
    """
    lowest = np.full(flow_lower.shape, infinity)
    highest = np.full(flow_lower.shape, -infinity)
    for band in bands:
        lower = np.maximum(flow_lower, band.min)
        upper = np.minimum(flow_upper, band.max)
        fits = lower <= upper
        # The division only counts where the band can flow out, which is where its efficiency was checked to be positive.
        down_efficiency = band.down_efficiency if band.min < 0 else 1.0
        change_lower, change_upper = (
            np.minimum(flow, 0) / down_efficiency
            + np.maximum(flow, 0) * band.up_efficiency
            for flow in (lower, upper)
        )
        lowest = np.where(fits, np.minimum(lowest, change_lower), lowest)
        highest = np.where(fits, np.maximum(highest, change_upper), highest)
    nothing_fits = lowest > highest
    return (
        np.where(nothing_fits, -infinity, lowest),
        np.where(nothing_fits, infinity, highest),
    )


@dataclass
class DeviceBounds:
    """The devices' bounds and coefficients, as arrays of shape (devices, time steps).

    These are the vectorized versions of the Pyomo implementation's Param rules (``device_max_select`` and so on),
    with a missing bound featuring as plus or minus infinity.
    The direct HiGHS backend builds its model from them,
    and the big-M of each commitment is derived from them (see :func:`commitment_deviation_bounds`),
    so the two cannot disagree on what a device is allowed to do.
    """

    stock_min: np.ndarray
    stock_max: np.ndarray
    derivative_min: np.ndarray
    derivative_max: np.ndarray
    efficiency: np.ndarray
    derivative_down_efficiency: np.ndarray
    derivative_up_efficiency: np.ndarray
    stock_delta: np.ndarray


def device_bounds(device_constraints: list[pd.DataFrame]) -> DeviceBounds:
    """Gather the :class:`DeviceBounds` from the device constraints, which must have their "stock delta" column filled in."""
    D = len(device_constraints)
    T = len(device_constraints[0].index)

    stock_min = np.empty((D, T))  # device_min_select
    stock_max = np.empty((D, T))  # device_max_select
    deriv_min = np.empty((D, T))  # device_derivative_min_select
    deriv_max = np.empty((D, T))  # device_derivative_max_select
    eff = np.empty((D, T))  # device_efficiency
    down_eff = np.empty((D, T))  # device_derivative_down_efficiency
    up_eff = np.empty((D, T))  # device_derivative_up_efficiency
    delta = np.empty((D, T))  # stock delta

    with np.errstate(invalid="ignore"):
        for d in range(D):
            dc = device_constraints[d]
            minv = _column(dc, "min")
            maxv = _column(dc, "max")
            eqv = _column(dc, "equals")
            # make min <= equals <= max where equals is given (see Pyomo reference)
            eq_hi = np.where(np.isnan(eqv), np.nan, np.fmax(eqv, minv))
            eq_lo = np.where(np.isnan(eqv), np.nan, np.fmin(eqv, maxv))
            stock_max[d] = np.where(
                np.isnan(maxv) & np.isnan(eqv), infinity, np.fmin(maxv, eq_hi)
            )
            stock_min[d] = np.where(
                np.isnan(minv) & np.isnan(eqv), -infinity, np.fmax(minv, eq_lo)
            )

            dminv = _column(dc, "derivative min")
            dmaxv = _column(dc, "derivative max")
            deqv = _column(dc, "derivative equals")
            deriv_max[d] = np.where(
                np.isnan(dmaxv) & np.isnan(deqv), infinity, np.fmin(dmaxv, deqv)
            )
            deriv_min[d] = np.where(
                np.isnan(dminv) & np.isnan(deqv), -infinity, np.fmax(dminv, deqv)
            )

            eff[d] = _column_or_default(dc, "efficiency", 1)
            down_eff[d] = _column_or_default(dc, "derivative down efficiency", 1)
            up_eff[d] = _column_or_default(dc, "derivative up efficiency", 1)
            delta[d] = _column(dc, "stock delta")

    return DeviceBounds(
        stock_min=stock_min,
        stock_max=stock_max,
        derivative_min=deriv_min,
        derivative_max=deriv_max,
        efficiency=eff,
        derivative_down_efficiency=down_eff,
        derivative_up_efficiency=up_eff,
        stock_delta=delta,
    )


@dataclass
class StockDeltaSlackSpec:
    """The stock delta slack of one device: how much of its stock delta it may leave out, and at what cost.

    The slack is added to the device's stock change, next to its stock delta.
    It can move the stock delta towards zero, but never past it:
    it can leave forecast usage unserved (a negative stock delta) or forecast gain unabsorbed (a positive one),
    but it can never create energy.
    So, per time step, the slack lies between ``lower`` and ``upper``,
    which are ``0`` and ``-stock delta``, in whichever order makes ``lower <= upper``.
    Its cost is ``cost`` times the slack, which is the breach price times the energy left out.
    """

    lower: np.ndarray
    upper: np.ndarray
    cost: np.ndarray


#: Relative discount on the stock delta slack's price, growing linearly from 0 at the first time step to this value at the last.
#: Leaving out the same energy at different times would otherwise cost the same, so the solver would pick the timing arbitrarily,
#: for instance leaving usage unserved while the stock is still full.
#: The discount makes the plan draw on its stock first, and leave the forecast out as late as possible,
#: which is also the best hedge in case the forecast turns out too high.
STOCK_DELTA_SLACK_TIE_BREAK = 1e-4


def stock_delta_slack_specs(
    device_constraints: list[pd.DataFrame], resolution
) -> dict[int, StockDeltaSlackSpec]:
    """Specify the stock delta slack of each device with a "stock delta breach price".

    The breach price is per MWh, and the stock delta is in MW (per time step),
    so leaving out a slack of ``s`` costs the price times ``s`` times the resolution in hours.
    Where the breach price is missing (NaN), the slack is fixed at zero, so the stock delta applies in full.
    The price is discounted slightly over the horizon (see :data:`STOCK_DELTA_SLACK_TIE_BREAK`).
    """
    hours = resolution / timedelta(hours=1)
    specs = {}
    for d, dc in enumerate(device_constraints):
        if "stock delta breach price" not in dc.columns:
            continue
        price = dc["stock delta breach price"].to_numpy(dtype=float)
        if np.isnan(price).all():
            continue
        delta = dc["stock delta"].to_numpy(dtype=float)
        priced = ~np.isnan(price)
        lower = np.where(priced, np.minimum(0, -delta), 0.0)
        upper = np.where(priced, np.maximum(0, -delta), 0.0)
        # A positive slack leaves out usage (negative delta), a negative slack leaves out gain (positive delta);
        # either way, the cost is the price times the energy left out.
        cost = np.where(priced, price * hours * np.sign(-delta), 0.0)
        cost = cost * (
            1 - STOCK_DELTA_SLACK_TIE_BREAK * np.arange(len(cost)) / max(len(cost), 1)
        )
        specs[d] = StockDeltaSlackSpec(lower=lower, upper=upper, cost=cost)
    return specs


#: Relative headroom of a commitment's Mc over the bound derived for its deviations.
#: A deviation at its derived bound then stays clear of Mc,
#: so a deviation that does sit at Mc tells that the bound was under-estimated (see :func:`commitment_big_m_failure`).
MC_HEADROOM = 0.01

#: A deviation within this relative distance of its Mc is taken to sit at it.
MC_HIT_TOLERANCE = 1e-6

#: The loose Mc is multiplied by this where the model leaves some flow unbounded,
#: for want of anything that bounds it.
LOOSE_MC_UNBOUNDED_FACTOR = 1e3

#: The expression each commitment class constrains, which is what :func:`commitment_deviation_bounds` knows how to bound.
#: The model builders compare a commitment's class to these exactly, so a subclass is not covered by its parent's entry:
#: a class missing here gets the loose Mc, and fails ``test_every_commitment_class_is_covered_by_the_big_m_derivation``.
COMMITMENT_EXPRESSIONS: dict[type, str] = {
    FlowCommitment: "flow",
    StockCommitment: "stock",
}


def _device_flow_intervals(problem: SchedulingProblem) -> tuple[np.ndarray, np.ndarray]:
    """An interval enclosing each device's flow (``ems_power``) at each time step, from the bounds the model puts on it.

    A missing bound features as plus or minus infinity.
    Every step below only uses constraints that both model builders impose,
    so leaving one out (a coupling or balance group, say) loosens the enclosure, and never invalidates it.
    """
    bounds = problem.device_bounds
    lower = bounds.derivative_min.copy()
    upper = bounds.derivative_max.copy()

    # Where a device may flow in both directions, the device sign constraints cap each direction at Md.
    if np.isfinite(problem.Md):
        two_way = (lower < 0) & (upper > 0)
        lower = np.where(two_way, np.maximum(lower, -problem.Md), lower)
        upper = np.where(two_way, np.minimum(upper, problem.Md), upper)

    # A banded device runs within one of its bands.
    for d, bands in problem.band_lookup.items():
        lower[d] = np.maximum(lower[d], min(band[0] for band in bands))
        upper[d] = np.minimum(upper[d], max(band[1] for band in bands))

    # An EMS constraint bounds the summed flow of its devices,
    # so each device is bounded by what the constraint leaves after the least (or most) the others can take.
    # Each constraint is applied to the intervals as they were before it, which keeps the result independent of the order of its devices.
    # Where only a share of a device's flow counts, what is left for it is that much larger in its own power.
    for g, ((ems_min, ems_max), devices) in enumerate(
        zip(problem.ems_bounds, problem.ems_constraint_device_groups)
    ):
        devices = [int(d) for d in devices]
        if not devices or len(set(devices)) != len(devices):
            continue
        shares = np.array(problem.ems_shares(g))[:, None]
        group_lower = lower[devices]
        group_upper = upper[devices]
        lower[devices] = np.maximum(
            group_lower,
            (ems_min - _sum_of_the_others(shares * group_upper, infinity)) / shares,
        )
        upper[devices] = np.minimum(
            group_upper,
            (ems_max - _sum_of_the_others(shares * group_lower, -infinity)) / shares,
        )
    return lower, upper


def _sum_of_the_others(values: np.ndarray, unbounded: float) -> np.ndarray:
    """Per row of ``values``, the sum over all other rows, which is ``unbounded`` as soon as one of them is not finite."""
    finite = np.isfinite(values)
    finite_values = np.where(finite, values, 0.0)
    not_finite = (~finite).astype(int)
    others_all_finite = not_finite.sum(axis=0) - not_finite == 0
    return np.where(
        others_all_finite, finite_values.sum(axis=0) - finite_values, unbounded
    )


def _stock_intervals(
    problem: SchedulingProblem, flow_lower: np.ndarray, flow_upper: np.ndarray
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """An interval enclosing each stock group's stock (``group_stock``) at each time step.

    Follows the stock recursion of the model, ``stock[j] = a[j] * stock[j-1] + b[j] * change[j]``, from the initial stock onwards,
    with ``change[j]`` enclosed by the devices' flow intervals, conversion efficiencies, stock deltas and stock delta slacks,
    and intersects each step with the stock bounds of the group's devices.
    Storage losses are part of the recursion, so they are covered without a term of their own.
    """
    bounds = problem.device_bounds
    T = flow_lower.shape[1]
    up_efficiency = bounds.derivative_up_efficiency
    down_efficiency = bounds.derivative_down_efficiency

    # The device sign constraints keep a device from flowing in both directions at once,
    # so its flow interval splits into one for the upwards and one for the downwards power.
    with np.errstate(invalid="ignore", divide="ignore"):
        change_lower = (
            np.minimum(flow_lower, 0) / down_efficiency
            + np.maximum(flow_lower, 0) * up_efficiency
            + bounds.stock_delta
        )
        change_upper = (
            np.minimum(flow_upper, 0) / down_efficiency
            + np.maximum(flow_upper, 0) * up_efficiency
            + bounds.stock_delta
        )
    # A conversion efficiency that is not positive makes no sense of the direction of a stock change,
    # so nothing is claimed about it (a NaN from 0 * inf or inf - inf is no claim either).
    senseless = ~(up_efficiency > 0) | ~(down_efficiency > 0)
    change_lower = np.where(senseless | np.isnan(change_lower), -infinity, change_lower)
    change_upper = np.where(senseless | np.isnan(change_upper), infinity, change_upper)
    # A device whose bands have efficiencies of their own does not convert at the device's.
    for d, bands in problem.converting_bands.items():
        lowest, highest = banded_stock_change_interval(
            bands, flow_lower[d], flow_upper[d]
        )
        change_lower[d] = lowest + bounds.stock_delta[d]
        change_upper[d] = highest + bounds.stock_delta[d]
    for d, spec in problem.stock_delta_slack_specs.items():
        change_lower[d] += spec.lower
        change_upper[d] += spec.upper

    # device_bounds: each device bounds the stock of its primary stock group, relative to its own initial stock.
    bound_lower = {g: np.full(T, -infinity) for g in problem.group_to_devices}
    bound_upper = {g: np.full(T, infinity) for g in problem.group_to_devices}
    for d, g in problem.device_to_group.items():
        initial_stock = problem.initial_stock_of(d)
        bound_lower[g] = np.maximum(bound_lower[g], bounds.stock_min[d] + initial_stock)
        bound_upper[g] = np.minimum(bound_upper[g], bounds.stock_max[d] + initial_stock)

    intervals = {}
    for g, devices in problem.group_to_devices.items():
        d0 = devices[0]
        a, b = loss_coefficient_arrays(bounds.efficiency[d0])
        a, b = a.tolist(), b.tolist()
        group_change_lower = change_lower[devices].sum(axis=0).tolist()
        group_change_upper = change_upper[devices].sum(axis=0).tolist()
        lowest, highest = bound_lower[g].tolist(), bound_upper[g].tolist()
        lower = upper = float(problem.initial_stock_of(d0))
        stock_lower, stock_upper = [], []
        for j in range(T):
            # Both coefficients are positive, so the recursion maps a lower bound onto a lower bound.
            lower = max(a[j] * lower + b[j] * group_change_lower[j], lowest[j])
            upper = min(a[j] * upper + b[j] * group_change_upper[j], highest[j])
            stock_lower.append(lower)
            stock_upper.append(upper)
        intervals[g] = (np.array(stock_lower), np.array(stock_upper))
    return intervals


def commitment_deviation_bounds(problem: SchedulingProblem) -> np.ndarray:
    """A bound on the absolute deviation of each sub-commitment, derived from the bounds the model already carries.

    A commitment row ties ``quantity + deviations`` to an expression of the model's variables:
    the summed flow of some devices (a flow commitment), or their summed stock change since the start (a stock commitment).
    With the commitment-sign constraints letting only one of the two deviations be non-zero,
    a deviation is at most the distance between the quantity and either end of an interval enclosing that expression.
    (A row that binds on one side only leaves its deviation free on the other, where the same bound covers every deviation worth choosing.)

    The interval comes from interval arithmetic over the expression, using the model's own bounds:
    device flow limits, EMS limits, power bands, stock bounds, and the stock recursion with its losses, stock deltas and slacks.
    So a commitment's bound follows its own expression and its own quantities,
    rather than one hand-assembled number having to cover every commitment (PR #2411).

    Returns infinity where no bound could be derived:
    a flow or stock that the model leaves unbounded, or a commitment class that :data:`COMMITMENT_EXPRESSIONS` does not cover.
    A bound holds up to floating-point rounding and the solver's feasibility tolerance, which :data:`MC_HEADROOM` covers.
    """
    enclosures = _ExpressionEnclosures(problem)
    deviation_bounds = np.zeros(len(problem.commitment_headers))
    for c, header in enumerate(problem.commitment_headers):
        expression = COMMITMENT_EXPRESSIONS.get(header["class"])
        if expression is None:
            deviation_bounds[c] = infinity
            continue
        quantities, time_steps, _, _ = header["active rows"]
        binding = np.isfinite(quantities)
        quantities, time_steps = quantities[binding], time_steps[binding]
        if len(quantities) == 0:
            continue
        for devices in _bound_device_sets(problem, c, expression):
            lower, upper = enclosures.of(
                expression, devices, header.get("device_share")
            )
            with np.errstate(invalid="ignore"):
                distance = np.maximum(
                    np.abs(upper[time_steps] - quantities),
                    np.abs(lower[time_steps] - quantities),
                )
            distance = np.where(np.isnan(distance), infinity, distance)
            deviation_bounds[c] = max(deviation_bounds[c], float(distance.max()))
    return deviation_bounds


def _bound_device_sets(problem: SchedulingProblem, c: int, expression: str) -> list:
    """The device sets whose expression the rows of sub-commitment ``c`` bind, one set per row family."""
    groups = problem.device_group_lookup.get(c)
    if groups:
        # grouped_commitment_equalities: one row per device group and time step.
        return [devices for devices in groups.values() if devices]
    if expression != "flow":
        # Bound by no constraint family (which prepare_scheduling_problem refuses).
        return []
    # ems_flow_commitment_equalities: all devices, or those of the commitment's commodity.
    commodity = problem.commitment_headers[c]["commodity"]
    if commodity is None:
        return [range(len(problem.device_constraints))]
    devices = problem.commodity_devices.get(commodity, set())
    return [devices] if devices else []


class _ExpressionEnclosures:
    """Intervals enclosing the expressions that commitment rows bind, per time step, computed once per expression and device set."""

    def __init__(self, problem: SchedulingProblem):
        self.problem = problem
        self.flow_lower, self.flow_upper = _device_flow_intervals(problem)
        # Each EMS constraint's devices with the share of each that counts, and its limits.
        self.ems_groups = [
            (
                {int(d): share for d, share in zip(devices, problem.ems_shares(g))},
                ems_min,
                ems_max,
            )
            for g, ((ems_min, ems_max), devices) in enumerate(
                zip(problem.ems_bounds, problem.ems_constraint_device_groups)
            )
            if devices and len(set(devices)) == len(devices)
        ]
        self._enclosures: dict[tuple, tuple[np.ndarray, np.ndarray]] = {}

    @cached_property
    def stock_intervals(self) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        return _stock_intervals(self.problem, self.flow_lower, self.flow_upper)

    def of(
        self, expression: str, devices, shares: dict[int, float] | None = None
    ) -> tuple[np.ndarray, np.ndarray]:
        """The (lower, upper) ends of the interval enclosing ``expression`` for ``devices``, each counting for its share (in full by default)."""
        shares = shares or {}
        members = frozenset((int(d), float(shares.get(int(d), 1.0))) for d in devices)
        key = (expression, members)
        if key not in self._enclosures:
            self._enclosures[key] = getattr(self, f"_{expression}")(dict(members))
        return self._enclosures[key]

    def _flow(self, shares: dict[int, float]) -> tuple[np.ndarray, np.ndarray]:
        """``ems_power`` times its share, summed over the devices, which an EMS constraint over some of them (with the same shares) bounds further."""

        def summed(flows: np.ndarray, members) -> np.ndarray:
            members = sorted(members)
            weights = np.array([shares[d] for d in members]).reshape(-1, 1)
            return (flows[members] * weights).sum(axis=0)

        lower = summed(self.flow_lower, shares)
        upper = summed(self.flow_upper, shares)
        for ems_shares, ems_min, ems_max in self.ems_groups:
            if ems_shares.items() <= shares.items():
                others = shares.keys() - ems_shares.keys()
                lower = np.maximum(lower, ems_min + summed(self.flow_lower, others))
                upper = np.minimum(upper, ems_max + summed(self.flow_upper, others))
        return lower, upper

    def _stock(self, devices: dict[int, float]) -> tuple[np.ndarray, np.ndarray]:
        """The stock change since the start, summed over the devices: each contributes the stock of its primary stock group, less its own initial stock."""
        T = self.flow_lower.shape[1]
        lower, upper = np.zeros(T), np.zeros(T)
        for d in sorted(devices):
            group_lower, group_upper = self.stock_intervals[
                self.problem.device_to_group[d]
            ]
            initial_stock = self.problem.initial_stock_of(d)
            lower = lower + group_lower - initial_stock
            upper = upper + group_upper - initial_stock
        return lower, upper


def loose_commitment_big_m(problem: SchedulingProblem) -> float:
    """One Mc that is safe for every commitment, by being crude: every magnitude in the problem, added up over devices and time steps.

    This is the value to fall back on:
    for a commitment whose deviation :func:`commitment_deviation_bounds` could not bound,
    and for solving again when a solve with the derived bounds cannot be trusted (see :func:`commitment_big_m_failure`).
    It is assembled independently of the derived bounds, so that an under-estimate there is not repeated here,
    and it leaves the LP relaxation as weak as a big-M makes it.

    Where the model leaves a flow unbounded, there is nothing to add up for it,
    so the sum of everything else is multiplied by :data:`LOOSE_MC_UNBOUNDED_FACTOR` instead.
    """
    bounds = problem.device_bounds
    lower = bounds.derivative_min
    upper = bounds.derivative_max
    if np.isfinite(problem.Md):
        two_way = (lower < 0) & (upper > 0)
        lower = np.where(two_way, np.maximum(lower, -problem.Md), lower)
        upper = np.where(two_way, np.minimum(upper, problem.Md), upper)
    up_efficiency = bounds.derivative_up_efficiency
    down_efficiency = bounds.derivative_down_efficiency
    sensible = (up_efficiency > 0) & (down_efficiency > 0)
    # The efficiencies of a device's own bands were checked already (see resolve_band_efficiencies).
    sensible[list(problem.converting_bands)] = True
    unbounded = not (np.isfinite(lower).all() and np.isfinite(upper).all())
    unbounded = unbounded or not sensible.all()

    # A flow moves a stock by at most its conversion gain.
    with np.errstate(invalid="ignore", divide="ignore"):
        gain = np.where(
            sensible, np.maximum(1, np.maximum(up_efficiency, 1 / down_efficiency)), 1
        )
    for d, bands in problem.converting_bands.items():
        gain[d] = 1
        for band in bands:
            if band.max > 0:
                gain[d] = np.maximum(gain[d], band.up_efficiency)
            if band.min < 0:
                gain[d] = np.maximum(gain[d], 1 / band.down_efficiency)
    flows = np.maximum(np.abs(lower), np.abs(upper))
    total = float(np.sum(np.where(np.isfinite(flows), flows, 0) * gain))
    total += float(np.sum(np.abs(bounds.stock_delta)))
    # The initial stock counts twice: as where the stock starts, and as what a stock change is measured against.
    total += 2 * sum(
        abs(float(problem.initial_stock_of(d)))
        for d in range(len(problem.device_constraints))
    )

    # A storage efficiency above 1 makes a stock grow by itself.
    growth = 1.0
    for devices in problem.group_to_devices.values():
        a, b = loss_coefficient_arrays(bounds.efficiency[devices[0]])
        growth = max(growth, float(np.prod(np.maximum(a, 1)) * max(1.0, b.max())))
    total *= growth

    # A stock commitment naming several devices of one stock group counts that stock once per device.
    multiplicity = 1
    for c, header in enumerate(problem.commitment_headers):
        if header["class"] == FlowCommitment:
            continue
        for devices in problem.device_group_lookup.get(c, {}).values():
            counts: dict[str, int] = {}
            for d in devices:
                g = problem.device_to_group[int(d)]
                counts[g] = counts.get(g, 0) + 1
            multiplicity = max(multiplicity, *counts.values(), 1)
    total *= multiplicity

    quantities = [
        np.abs(header["active rows"][0]) for header in problem.commitment_headers
    ]
    quantities = np.concatenate(quantities) if quantities else np.zeros(0)
    quantities = quantities[np.isfinite(quantities)]
    if len(quantities):
        total += float(quantities.max())

    if unbounded:
        total *= LOOSE_MC_UNBOUNDED_FACTOR
    return max(total, 1.0)


def commitment_big_ms(problem: SchedulingProblem) -> np.ndarray:
    """The Mc of each sub-commitment: the bound derived for its deviations, with headroom, or the loose Mc where there is none.

    Each is 1 MW at least, like Md.
    """
    deviation_bounds = commitment_deviation_bounds(problem)
    return np.where(
        np.isfinite(deviation_bounds),
        np.maximum(deviation_bounds * (1 + MC_HEADROOM), 1.0),
        problem.loose_Mc,
    )


def commitment_big_m_failure(
    problem: SchedulingProblem,
    Mc: np.ndarray,
    termination_condition,
    upwards_deviations: Sequence[float],
    downwards_deviations: Sequence[float],
) -> str | None:
    """Why the outcome of a solve under these commitment big-Ms cannot be trusted, or None when it can.

    An Mc that under-estimates a deviation cuts off part of the feasible region,
    which shows as a problem that turns out infeasible, or as a deviation that sits at its Mc,
    which :data:`MC_HEADROOM` puts out of reach of any deviation within its derived bound.
    A deviation that its rows leave free in the direction it took is not counted (see :func:`_deviation_is_determined`).
    The model builders then solve again under the loose Mc (see :func:`loose_commitment_big_m`),
    so that such an under-estimate costs solve time and a line in the log, rather than a schedule.

    These two symptoms are what one solve can tell, and they do not catch every under-estimate.
    The cost curve not being convex, the solver may also settle on the other side of a commitment, away from Mc,
    when that beats what Mc leaves of the side that was cut off: a worse schedule, with nothing to notice it by.
    That is what the tests are for, which hold the derived bounds against the loose Mc (``test_big_m_differential.py``).
    """
    if "infeasible" in str(termination_condition).lower():
        return "the problem is infeasible"
    upwards = np.abs(np.asarray(upwards_deviations, dtype=float))
    downwards = np.abs(np.asarray(downwards_deviations, dtype=float))
    at_Mc = np.asarray(Mc) * (1 - MC_HIT_TOLERANCE)
    hits = [
        int(c)
        for c in np.flatnonzero((upwards >= at_Mc) | (downwards >= at_Mc))
        if any(
            _deviation_is_determined(problem.commitment_headers[c], column)
            for column, deviations in zip(PRICE_COLUMNS, (upwards, downwards))
            if deviations[c] >= at_Mc[c]
        )
    ]
    if hits:
        c = hits[0]
        identity = _identify_commitment(
            problem.commitment_headers[c], problem.commitment_mapping[c]
        )
        return f"the deviation of {identity} sits at its Mc of {float(Mc[c]):g}" + (
            f" (as do {len(hits) - 1} more)" if len(hits) > 1 else ""
        )
    return None


def solve_under_commitment_big_ms(problem: SchedulingProblem, solve):
    """Solve under the derived commitment big-Ms, and again under the loose Mc when the outcome cannot be trusted.

    This is the safety net under :func:`commitment_deviation_bounds`, shared by both model builders:
    should a bound ever under-estimate a deviation in a way that shows (see :func:`commitment_big_m_failure`, also for what does not show),
    that costs a second solve and an error in the log, rather than a missing or a wrong schedule.

    :param solve:   Called with the Mc of each sub-commitment (or None under a convex cost curve, which needs none),
                    to solve the model under it and return ``(termination condition, upwards deviations, downwards deviations)``,
                    followed by anything else the model builder wants back.
    :returns:       What ``solve`` returned for the solve that stands.
    """
    if problem.convex_cost_curve:
        return solve(None)
    Mc = problem.Mc
    outcome = solve(Mc)
    failure = commitment_big_m_failure(problem, Mc, *outcome[:3])
    if failure is None or not (Mc < problem.loose_Mc).any():
        return outcome
    loose_outcome = solve(np.maximum(Mc, problem.loose_Mc))
    still_infeasible = "infeasible" in str(loose_outcome[0]).lower()
    if "infeasible" in str(outcome[0]).lower() and still_infeasible:
        # Infeasible either way, so Mc had nothing to do with it.
        return loose_outcome
    current_app.logger.error(
        "The big-M bounding the commitment deviations (Mc) may have been derived too tight for this scheduling problem:"
        f" {failure}. Solved again under the loose Mc of {problem.loose_Mc:g}, with outcome '{loose_outcome[0]}'."
        " The schedule stands, but please report this, as it points at a bound that commitment_deviation_bounds misses."
    )
    return loose_outcome


def _deviation_is_determined(header: SubCommitmentHeader, price_column: str) -> bool:
    """Whether the model's rows determine a sub-commitment's deviation in the direction that ``price_column`` prices.

    A sub-commitment that carries one price column only (a half of a group of several time steps) has rows that bind on one side,
    which leaves its deviation in that column's direction free to grow.
    Nothing but Mc and the price then decides where the solver leaves it:
    at an arbitrary value when it is free of charge, and at Mc itself when it is rewarded,
    in which case the problem is unbounded but for Mc, whatever its value.
    Either way, finding such a deviation at Mc says nothing about Mc.
    """
    return header["price columns"] != (price_column,)


@dataclass
class SchedulingProblem:
    """Everything both scheduler backends need before building their model.

    Produced by :func:`prepare_scheduling_problem`;
    see ``device_scheduler``'s docstring for what the underlying arguments mean.
    """

    #: Timing, taken from the first device
    start: object
    end: object
    resolution: object

    #: Device constraints, with a "stock delta" column guaranteed to be present
    device_constraints: list[pd.DataFrame]

    #: EMS constraints, normalised to a list, plus the device indices each applies to
    ems_constraints_list: list[pd.DataFrame]
    ems_constraint_device_groups: list[list[int]]

    #: device -> its primary stock group key, and stock group key -> member devices
    device_to_group: dict[int, str]
    group_to_devices: dict[str, list[int]]

    #: Sub-commitments (one per commitment group and deviation direction), and the
    #: mapping from each sub-commitment index back to its original commitment index
    commitments: Sequence[pd.DataFrame]
    commitment_mapping: dict[int, int]

    #: Each sub-commitment's header, gathered while splitting, which the model builders read instead of its frame.
    commitment_headers: list[SubCommitmentHeader]

    #: sub-commitment index -> {device group label -> member device indices}
    device_group_lookup: dict[int, dict]

    #: Per merged sub-commitment index, the ``(original index, upwards price, downwards price)`` of each
    #: commitment merged into it, so that its share of the realised cost can be worked out again.
    merged_constituents: dict[int, list[tuple]]

    #: Whether every commitment's deviation prices describe a convex cost curve
    #: (a non-convex curve needs binary commitment-sign variables).
    #: A merged sub-commitment is judged on the summed prices it carries, which is the point of merging it.
    convex_cost_curve: bool

    #: Big-M bounding the search space for device power.
    #: Its counterparts for commitment deviations are :attr:`Mc` and :attr:`loose_Mc`.
    Md: float

    #: device index -> its signed power bands (S2 operation modes)
    band_lookup: dict[int, list[PowerBand]]

    #: (group index, device index, coefficient) triples for hard flow-coupling constraints
    coupling_device_specs: list[tuple[int, int, float]]

    #: device lists of the balance groups (internal commodity nodes), empty groups dropped
    balance_group_specs: list[list[int]]

    initial_stock: float | list[float]

    #: device index -> the bounds and objective coefficients of its stock delta slack, per time step.
    #: Only devices with a "stock delta breach price" are listed (see :func:`stock_delta_slack_specs`).
    stock_delta_slack_specs: dict[int, StockDeltaSlackSpec] = field(
        default_factory=dict
    )

    #: Per EMS constraint, the share of each device's flow that counts, by device index (None where every device counts in full).
    #: See :meth:`ems_shares`.
    ems_constraint_shares: list[dict[int, float] | None] | None = None

    #: The commitments as passed in, before the sub-commitment split.
    #: Only kept to derive :attr:`commodity_devices` lazily.
    original_commitments: list[pd.DataFrame] = field(default_factory=list, repr=False)

    def ems_shares(self, g: int) -> list[float]:
        """The share of each device's flow that counts towards EMS constraint ``g``, aligned with the constraint's devices."""
        shares = (
            self.ems_constraint_shares[g] if self.ems_constraint_shares else None
        ) or {}
        return [
            float(shares.get(int(d), 1.0)) for d in self.ems_constraint_device_groups[g]
        ]

    def commitment_share(self, c: int, d) -> float:
        """The share of device ``d``'s flow that counts towards sub-commitment ``c``."""
        shares = self.commitment_headers[c].get("device_share")
        return float(shares.get(int(d), 1.0)) if shares else 1.0

    def initial_stock_of(self, d) -> float:
        """The initial stock of device ``d``, defaulting to 0.

        Device indices reaching this from a commitment's "device" column may be numpy floats, hence the cast.
        """
        if isinstance(self.initial_stock, list):
            # No initial stock defined for inflexible device
            d = int(d)
            return self.initial_stock[d] if d < len(self.initial_stock) else 0
        return self.initial_stock

    @cached_property
    def Mc(self) -> np.ndarray:
        """Big-M bounding the search space for the deviations of each sub-commitment (see :func:`commitment_big_ms`).

        Derived on first use: only the commitment-sign constraints of a non-convex cost curve need it.
        """
        return commitment_big_ms(self)

    @cached_property
    def loose_Mc(self) -> float:
        """One big-M that is safe for the deviations of every sub-commitment, to fall back on (see :func:`loose_commitment_big_m`)."""
        return loose_commitment_big_m(self)

    @cached_property
    def converting_bands(self) -> dict[int, list[PowerBand]]:
        """device index -> its power bands, for the devices with a band that states an efficiency of its own.

        The efficiencies are resolved to one value per time step (see :func:`resolve_band_efficiencies`).
        The stock of these devices depends on which band they run in,
        so the model needs their power per band, and these devices are the only ones to get variables for it.
        """
        return {
            d: resolve_band_efficiencies(
                bands,
                self.device_bounds.derivative_up_efficiency[d],
                self.device_bounds.derivative_down_efficiency[d],
            )
            for d, bands in self.band_lookup.items()
            if any(band.has_own_efficiency for band in bands)
        }

    @cached_property
    def device_bounds(self) -> DeviceBounds:
        """The devices' bounds and coefficients as (device, time step) arrays, gathered on first use."""
        return device_bounds(self.device_constraints)

    @cached_property
    def ems_bounds(self) -> list[tuple[np.ndarray, np.ndarray]]:
        """Per EMS constraint, the (minimum, maximum) summed flow of its devices per time step, a missing limit featuring as infinity."""
        bounds = []
        for ems_constraints in self.ems_constraints_list:
            v_min = _column(ems_constraints, "derivative min")
            v_max = _column(ems_constraints, "derivative max")
            bounds.append(
                (
                    np.where(np.isnan(v_min), -infinity, v_min),
                    np.where(np.isnan(v_max), infinity, v_max),
                )
            )
        return bounds

    @cached_property
    def commodity_devices(self) -> dict:
        """commodity -> set(device indices).

        Computed on demand: only the EMS-level flow commitment constraints need it,
        and the per-row scan is not cheap enough to pay for unconditionally.
        """
        commodity_devices: dict = {}
        for df in self.original_commitments:
            if "commodity" not in df.columns or "device" not in df.columns:
                continue

            for _, row in df[["commodity", "device"]].dropna().iterrows():
                devices = row["device"]
                if not isinstance(devices, (list, tuple, set)):
                    devices = [devices]

                commodity_devices.setdefault(row["commodity"], set()).update(devices)
        return commodity_devices


def prepare_scheduling_problem(  # noqa C901
    device_constraints: list[pd.DataFrame],
    ems_constraints: pd.DataFrame | list[pd.DataFrame],
    commitment_quantities: list[pd.Series] | None = None,
    commitment_downwards_deviation_price: list[pd.Series] | list[float] | None = None,
    commitment_upwards_deviation_price: list[pd.Series] | list[float] | None = None,
    commitments: list[pd.DataFrame] | list[Commitment] | None = None,
    initial_stock: float | list[float] = 0,
    stock_groups: dict[int, list[int]] | None = None,
    ems_constraint_groups: list[list[int]] | None = None,
    device_power_bands: (
        list[list[PowerBand | tuple[float, float]] | None] | None
    ) = None,
    coupling_groups: dict[str, list[tuple[int, float]]] | None = None,
    balance_groups: dict[str, list[int]] | None = None,
    ems_constraint_shares: list[dict[int, float] | None] | None = None,
) -> SchedulingProblem:
    """Normalise and validate ``device_scheduler``'s arguments into a SchedulingProblem.

    .. note:: This adds a "stock delta" column to the passed ``device_constraints`` DataFrames in place,
        as the schedulers have always done.
    """
    # Get timing from first device
    start = device_constraints[0].index.to_pydatetime()[0]
    # Workaround for https://github.com/pandas-dev/pandas/issues/53643. Was: resolution = pd.to_timedelta(device_constraints[0].index.freq)
    resolution = pd.to_timedelta(device_constraints[0].index.freq).to_pytimedelta()
    end = device_constraints[0].index.to_pydatetime()[-1] + resolution

    # Normalise EMS constraints to a list of (DataFrame, device-group) pairs.
    # A single DataFrame (legacy behaviour) applies to the summed flow of all devices;
    # a list of DataFrames applies one EMS-level constraint per device group, as set up
    # per commodity by the StorageScheduler.
    all_devices = list(range(len(device_constraints)))
    if isinstance(ems_constraints, pd.DataFrame):
        ems_constraints_list = [ems_constraints]
        ems_constraint_device_groups = [all_devices]
    else:
        ems_constraints_list = ems_constraints
        if ems_constraint_groups is None:
            if len(ems_constraints_list) > 1:
                raise ValueError(
                    "When passing multiple EMS constraint DataFrames, you must also specify ems_constraint_groups."
                )
            ems_constraint_device_groups = [all_devices for _ in ems_constraints_list]
        else:
            ems_constraint_device_groups = ems_constraint_groups
    if ems_constraint_shares is not None:
        if len(ems_constraint_shares) != len(ems_constraints_list):
            raise ValueError(
                f"ems_constraint_shares lists {len(ems_constraint_shares)} EMS constraints, "
                f"while ems_constraints lists {len(ems_constraints_list)}."
            )
        if any(
            share <= 0
            for shares in ems_constraint_shares
            for share in (shares or {}).values()
        ):
            raise ValueError("The shares in ems_constraint_shares must be positive.")

    # map device -> primary stock group (used for per-device stock bounds)
    # and map stock group -> all member devices (used for stock accumulation).
    device_to_group = {}
    group_to_devices: dict[str, list[int]] = {}

    # Group keys are namespaced strings: a declared stock group's key (a state-of-charge sensor id)
    # could otherwise collide with the device index of an ungrouped device,
    # silently merging that device into the stock group.
    #
    # A device may belong to more than one stock group —
    # a commodity converter (e.g. a steamer bridging a heat node and a steam node) participates in every node it touches,
    # so ``group_to_devices`` keeps the full (possibly overlapping) membership.
    # ``device_to_group`` records only the primary group (first assignment wins),
    # used where a single owning group is needed (per-device stock bounds).
    if stock_groups:
        for g, devices in stock_groups.items():
            gkey = f"stock:{g}"
            group_to_devices[gkey] = list(devices)
            for d in devices:
                device_to_group.setdefault(d, gkey)
    # Devices not in any stock group (e.g. inflexible devices) form individual groups.
    for d in range(len(device_constraints)):
        if d not in device_to_group:
            gkey = f"device:{d}"
            device_to_group[d] = gkey
            group_to_devices[gkey] = [d]

    # The stock recursion is modelled once per stock group, using the group's shared
    # storage efficiency, so devices sharing a stock may not declare different ones.
    for g, group_devices in group_to_devices.items():
        if len(group_devices) > 1:
            # A missing efficiency column means the default (no losses) applies.
            group_efficiency = device_constraints[group_devices[0]].get("efficiency")
            for d in group_devices[1:]:
                efficiency = device_constraints[d].get("efficiency")
                if (
                    (efficiency is None) != (group_efficiency is None)
                    or efficiency is not None
                    and not efficiency.equals(group_efficiency)
                ):
                    raise ValueError(
                        f"Devices {group_devices} share stock group {g} but have different"
                        " storage efficiencies. The storage efficiency is a property of the"
                        " shared stock, so define it once per stock group."
                    )
            if isinstance(initial_stock, list):
                group_initial_stocks = {
                    initial_stock[d] if d < len(initial_stock) else 0
                    for d in group_devices
                }
                if len(group_initial_stocks) > 1:
                    raise ValueError(
                        f"Devices {group_devices} share stock group {g} but have different"
                        " initial stocks. The initial stock is a property of the shared"
                        " stock, so define it once per stock group."
                    )

    # Collect (group_index, device_index, coefficient) triples for coupling constraints.
    # Each device in each group will be constrained: P[d, j] == coeff * alpha[group, j],
    # where alpha is a free variable representing the common normalised flow.
    coupling_device_specs: list[tuple[int, int, float]] = []
    if coupling_groups:
        for g_idx, (_group_name, members) in enumerate(coupling_groups.items()):
            for d_idx, coeff in members:
                coupling_device_specs.append((g_idx, d_idx, coeff))

    # Collect the device lists of the balance groups (internal commodity nodes).
    balance_group_specs: list[list[int]] = []
    if balance_groups:
        balance_group_specs = [
            list(devices) for devices in balance_groups.values() if devices
        ]

    # Move commitments from old structure to new
    if commitments is None:
        commitments = []
    else:
        commitments = [
            c.to_frame() if isinstance(c, Commitment) else c for c in commitments
        ]
    if commitment_quantities is not None:
        for quantity, down, up in zip(
            commitment_quantities,
            commitment_downwards_deviation_price,
            commitment_upwards_deviation_price,
        ):

            # Turn prices per commitment into prices per commitment flow
            if all(isinstance(price, float) for price in down) or isinstance(
                down, float
            ):
                down = initialize_series(down, start, end, resolution)
            if all(isinstance(price, float) for price in up) or isinstance(up, float):
                up = initialize_series(up, start, end, resolution)

            group = initialize_series(list(range(len(down))), start, end, resolution)
            df = initialize_df(
                ["quantity", "downwards deviation price", "upwards deviation price"],
                start,
                end,
                resolution,
            )
            df["quantity"] = quantity
            df["downwards deviation price"] = down
            df["upwards deviation price"] = up
            df["group"] = group
            commitments.append(df)

    # Check if commitments have the same time window and resolution as the constraints
    for commitment in commitments:
        start_c = commitment.index.to_pydatetime()[0]
        resolution_c = pd.to_timedelta(commitment.index.freq)
        end_c = commitment.index.to_pydatetime()[-1] + resolution
        if not (start_c == start and end_c == end):
            raise Exception(
                "Not implemented for different time windows.\n(%s,%s)\n(%s,%s)"
                % (start, end, start_c, end_c)
            )
        if resolution_c != resolution:
            raise Exception(
                "Not implemented for different resolutions.\n%s\n%s"
                % (resolution, resolution_c)
            )

    original_commitments = list(commitments)
    (
        commitments,
        commitment_mapping,
        commitment_headers,
    ) = convert_commitments_to_subcommitments(commitments)

    device_group_lookup: dict[int, dict] = {}

    # The device/device_group/stock values come from commitment_headers, sliced from each commitment while it was split.
    # Reading them back off the sub-commitment frames meant several pandas lookups per group, and a group is usually one time step.
    for c, header in enumerate(commitment_headers):
        # Stock-scoped commitments couple to their stock group as a whole, regardless
        # of which device index they name: the group's first device carries the group's
        # stock, so a single-member group suffices (also avoiding double-counting the
        # shared stock when the commitment names multiple members).
        if header["stock"] is not None:
            stock_group_key = f"stock:{int(header['stock'])}"
            if stock_group_key in group_to_devices:
                device_group_lookup[c] = {
                    stock_group_key: {group_to_devices[stock_group_key][0]}
                }
                continue

        device_values = header["device"]
        if device_values is None:
            # EMS-level commitment: no device grouping needed here;
            # handled by ems_flow_commitment_equalities.
            continue

        has_device_group = header["has_device_group"]
        if has_device_group:
            group_values = header["device_group"]
        else:
            # Backwards-compatible default: each device is its own group.
            # This preserves the behaviour of old-style DataFrame commitments that
            # pre-date the device_group feature (e.g. from initialize_device_commitment).
            group_values = device_values

        groups: dict = {}
        for d, g in zip(device_values, group_values):
            # Skip what the previous dropna() dropped:
            # a missing device, or a missing group label when the commitment declares groups.
            if _is_missing(d) or (has_device_group and _is_missing(g)):
                continue

            if isinstance(d, (list, tuple, set, np.ndarray)):
                devices = set(d)
            else:
                devices = {d}

            groups.setdefault(g, set()).update(devices)

        device_group_lookup[c] = groups

    # Each commitment carries its own pair of deviation variables, priced by its own pair of prices,
    # so a convex cost curve is a property of one commitment at a time:
    # deviating upwards has to cost at least what deviating downwards pays.
    # Summing the prices of every commitment per time step instead would let one commitment's prices mask another's non-convexity,
    # which leaves out the commitment-sign variables that keep such a commitment bounded (GH#2534).
    # The prices come from the constant columns gathered while splitting, not from the one-row frames, of which there is usually one per time step.
    def _is_convex(header: SubCommitmentHeader) -> bool:
        """Deviating upwards costs at least what deviating downwards pays."""
        return header_price(header, "upwards deviation price") >= header_price(
            header, "downwards deviation price"
        )

    split_headers = commitment_headers

    def _worth_merging(members: list[int]) -> bool:
        """Whether merging this group of interchangeable sub-commitments saves the sign variables.

        A group that is already convex throughout needs none to begin with, so merging it would change a model for nothing.
        A group whose summed prices are still not convex needs them either way, and merging it would only hide which member asked for them.
        What is left is the group this is for: one that is not convex member by member, and is once its prices are added up.
        """
        if all(_is_convex(split_headers[member]) for member in members):
            return False
        summed = {
            column: sum(
                header_price(split_headers[member], column) for member in members
            )
            for column in PRICE_COLUMNS
        }
        return summed["upwards deviation price"] >= summed["downwards deviation price"]

    # Sub-commitments whose constraints are interchangeable say the same thing, so one of them can carry the group,
    # priced on their summed prices. That leaves one deviation to inflate rather than one each,
    # which is what lets a commitment that is not convex on its own be carried by a partner that more than compensates,
    # and it drops the duplicates' variables and rows rather than constraining them to agree (GH#2534).
    (
        commitments,
        commitment_headers,
        commitment_mapping,
        device_group_lookup,
        merged_constituents,
    ) = _merge_interchangeable(
        commitments,
        commitment_headers,
        commitment_mapping,
        device_group_lookup,
        _worth_merging,
    )

    # With no commitments at all, there is nothing to make the curve non-convex.
    # A merged sub-commitment is judged on the summed prices it now carries, which is the point of having merged it.
    convex_cost_curve = all(_is_convex(header) for header in commitment_headers)

    bigM_columns = ["derivative max", "derivative min", "derivative equals"]
    # Md is used to constrain the search space for device power.
    # Its counterpart for commitment deviations, Mc, is derived per commitment, when a non-convex cost curve asks for it (see SchedulingProblem.Mc).
    Md = np.nanmax([np.nanmax(d[bigM_columns].abs()) for d in device_constraints])

    # Md has to be 1 MW, at least.
    Md = max(Md, 1)

    for d in range(len(device_constraints)):
        if "stock delta" not in device_constraints[d].columns:
            device_constraints[d]["stock delta"] = 0
        else:
            device_constraints[d]["stock delta"] = (
                device_constraints[d]["stock delta"].astype(float).fillna(0)
            )

    # Look up power bands (S2 operation modes) per device
    if device_power_bands is None:
        device_power_bands = [None] * len(device_constraints)
    elif len(device_power_bands) != len(device_constraints):
        raise ValueError(
            f"device_power_bands lists {len(device_power_bands)} devices, "
            f"while device_constraints lists {len(device_constraints)} devices."
        )
    band_lookup: dict[int, list[PowerBand]] = {}
    for d, bands in enumerate(device_power_bands):
        for band in bands or []:
            if not (isinstance(band, PowerBand) or len(band) == 2) or band[0] > band[1]:
                raise ValueError(
                    f"Invalid power band {band} for device {d}: "
                    f"expected a (min, max) pair with min <= max."
                )
            band_lookup.setdefault(d, []).append(PowerBand(*band))

    problem = SchedulingProblem(
        start=start,
        end=end,
        resolution=resolution,
        device_constraints=device_constraints,
        ems_constraints_list=ems_constraints_list,
        ems_constraint_device_groups=ems_constraint_device_groups,
        device_to_group=device_to_group,
        group_to_devices=group_to_devices,
        commitments=commitments,
        commitment_mapping=commitment_mapping,
        commitment_headers=commitment_headers,
        device_group_lookup=device_group_lookup,
        merged_constituents=merged_constituents,
        convex_cost_curve=convex_cost_curve,
        Md=Md,
        band_lookup=band_lookup,
        coupling_device_specs=coupling_device_specs,
        balance_group_specs=balance_group_specs,
        initial_stock=initial_stock,
        stock_delta_slack_specs=stock_delta_slack_specs(device_constraints, resolution),
        original_commitments=original_commitments,
        ems_constraint_shares=ems_constraint_shares,
    )
    _validate_commitments_are_enforceable(problem)
    return problem


def _validate_commitments_are_enforceable(problem: SchedulingProblem) -> None:
    """Raise when a sub-commitment would be bound by no constraint family.

    The model only binds a commitment through its device groups (``grouped_commitment_equalities``),
    or, for a flow commitment naming no device, through the EMS-level flow constraints (``ems_flow_commitment_equalities``).
    A commitment reaching neither family leaves its deviation variables in the objective without any constraint:
    the commitment is silently dropped, or, when a deviation price has the favourable sign, the problem becomes unbounded.
    """
    for c, header in enumerate(problem.commitment_headers):
        groups = problem.device_group_lookup.get(c)
        if groups:
            if any(groups.values()):
                continue
            raise ValueError(
                f"{_identify_commitment(header, problem.commitment_mapping[c])}"
                " names only empty device groups, so no constraint would bind it."
            )

        identity = _identify_commitment(header, problem.commitment_mapping[c])
        # No device grouping: only the EMS-level flow constraints could bind it.
        if header["class"] != FlowCommitment:
            raise ValueError(
                f"{identity} is a stock commitment that names no device and no known stock group, so no constraint would bind it."
            )
        commodity = header["commodity"]
        if commodity is not None and not problem.commodity_devices.get(commodity):
            raise ValueError(
                f"{identity} names commodity '{commodity}', but no commitment maps devices to that commodity, so no constraint would bind it."
            )


def _identify_commitment(header: SubCommitmentHeader, original_index: int) -> str:
    """Identify a commitment the way the user knows it: by its name, when available.

    Takes the sub-commitment's :class:`SubCommitmentHeader`.
    Commitments passed as plain DataFrames carry no name column, so those fall back to the index alone.
    The name is quoted with ``repr``, which switches quote style when the name itself contains a quote.
    """
    name = header.get("name")
    if name is not None:
        return f"Commitment {str(name)!r} (index {original_index})"
    return f"Commitment {original_index}"


def aggregate_subcommitment_costs(
    subcommitment_costs: dict,
    commitment_mapping: dict,
    merged_constituents: dict | None = None,
    deviations: dict | None = None,
) -> dict:
    """Sum sub-commitment costs back onto the commitments they were split from.

    A merged sub-commitment stands for several commitments at once, so its realised cost is shared out by their own prices
    against the deviation they share: a commitment priced ``up_i`` and ``down_i`` carries ``u * up_i + d * down_i`` of it.
    That is exact rather than apportioned, because the deviation is one and the same for every commitment merged into it,
    which is why merging them costs nothing in what can be reported afterwards.

    Costs come back ordered by commitment, since callers read them off alongside the commitments themselves.

    :param deviations: per sub-commitment index, its realised ``(upwards, downwards)`` deviation, signed as the solver holds them.
    """
    commitment_costs: dict = {}
    merged_constituents = merged_constituents or {}
    deviations = deviations or {}
    for g, v in subcommitment_costs.items():
        constituents = merged_constituents.get(g)
        if constituents is None:
            c = commitment_mapping[g]
            commitment_costs[c] = commitment_costs.get(c, 0) + v
            continue
        upwards, downwards = deviations.get(g, (0.0, 0.0))
        for c, up_price, down_price in constituents:
            commitment_costs[c] = (
                commitment_costs.get(c, 0) + upwards * up_price + downwards * down_price
            )
    return dict(sorted(commitment_costs.items()))


def aggregate_commodity_costs(
    commitments: Sequence[pd.DataFrame] | list[SubCommitmentHeader],
    subcommitment_costs: dict,
) -> dict:
    """Sum sub-commitment costs per commodity, skipping commitments without one.

    Accepts either the sub-commitment frames or their :class:`SubCommitmentHeader`;
    the latter avoids re-indexing every frame.
    """
    commodity_costs: dict = {}
    for c, commitment in enumerate(commitments):
        commodity = (
            commitment["commodity"]
            if isinstance(commitment, dict)
            else _first_row_value(commitment, "commodity")
        )
        if commodity is None:
            continue
        commodity_costs[commodity] = (
            commodity_costs.get(commodity, 0) + subcommitment_costs[c]
        )
    return commodity_costs


def planned_power_per_device(
    power_per_device, start, end, resolution
) -> list[pd.Series]:
    """Turn each device's planned power values into a time series."""
    return [
        initialize_series(
            data=list(values),
            start=start,
            end=end,
            resolution=to_offset(resolution),
        )
        for values in power_per_device
    ]
