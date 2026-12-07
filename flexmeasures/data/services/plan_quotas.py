"""Enforce organisation plan quotas for all ORM creation paths."""

from collections import defaultdict
from collections.abc import Mapping

from sqlalchemy import event, func, inspect, select
from sqlalchemy.orm import Session

from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Account, Plan, User

QUOTAS = {
    "users": ("active users", User, "account_id", "max_users"),
    "assets": ("assets", GenericAsset, "account_id", "max_assets"),
    "clients": (
        "client organisations",
        Account,
        "consultancy_account_id",
        "max_clients",
    ),
}


PLAN_QUOTA_CHANGE_EFFECT = (
    "Existing users, assets (including sub-assets) and client links stay in place. "
    "FlexMeasures refuses additions or reactivations that would exceed a quota."
)


class PlanQuotaExceeded(Exception):
    """An organisation's plan prevents an operation."""


def get_plan_usage(
    session: Session, account_id: int, *resources: str
) -> dict[str, int]:
    """Count an organisation's quota usage for the requested resources, or all three."""
    usage = {}
    for resource in resources or QUOTAS:
        _, model, field, _ = QUOTAS[resource]
        query = (
            select(func.count())
            .select_from(model)
            .where(getattr(model, field) == account_id)
        )
        if model is User:
            query = query.where(User.active.is_(True))
        usage[resource] = session.scalar(query) or 0
    return usage


def _quota_usage_message(plan: str, label: str, limit: int, current: int) -> str:
    allowance = f"at most {limit}" if limit else "no"
    resource = label.removesuffix("s") if limit == 1 else label
    message = f"{plan} allows {allowance} {resource}."
    if limit or current:
        message += f" The organisation has {current}."
    return message


def get_plan_quota_warning(plan: Plan, usage: Mapping[str, int]) -> str:
    """Explain what the selected plan would restrict at the organisation's current usage."""
    warnings = []
    for resource, (label, _, _, limit_field) in QUOTAS.items():
        limit = getattr(plan, limit_field)
        current = usage[resource]
        if limit is None or current < limit:
            continue
        if resource == "clients" and limit == current == 0:
            # Most organisations serve no clients, so a plan without them takes nothing away.
            continue
        warnings.append(
            _quota_usage_message("The selected plan", label, limit, current)
        )
    if warnings:
        warnings.append(PLAN_QUOTA_CHANGE_EFFECT)
    return "\n".join(warnings)


def get_organisations_over_plan_quotas(
    session: Session, plan: Plan, limits: Mapping[str, int]
) -> list[str]:
    """Name each organisation on the plan whose usage is above one of the given limits, one line per organisation and quota.

    The limits are keyed by resource (users, assets or clients), so that a tightened plan can say whom it puts over a quota.
    """
    lines = []
    for account in plan.accounts:
        usage = get_plan_usage(session, account.id, *limits)
        for resource, limit in limits.items():
            if usage[resource] > limit:
                label = QUOTAS[resource][0]
                message = _quota_usage_message(
                    "the plan", label, limit, usage[resource]
                )
                lines.append(f"{account.name} (ID: {account.id}): {message}")
    return lines


def _quota_error(label: str, limit: int, current: int) -> PlanQuotaExceeded:
    message = _quota_usage_message("This organisation's plan", label, limit, current)
    if limit == 0:
        return PlanQuotaExceeded(f"{message} Ask an administrator to change the plan.")
    remedy = {
        "active users": "Deactivate another user or ask an administrator to change the plan.",
        "assets": "Remove or transfer assets, or ask an administrator to change the plan.",
        "client organisations": "Ask an administrator to unlink clients or change the plan.",
    }[label]
    return PlanQuotaExceeded(f"{message} {remedy}")


def _target_id(obj, field: str) -> int | None:
    """Resolve a target even when an ORM relationship set its foreign key later."""
    relationship = _relationship_for(obj, field)
    relationship_history = inspect(obj).attrs[relationship].history
    if relationship_history.has_changes():
        related = getattr(obj, relationship)
        return related.id if related is not None else None
    value = getattr(obj, field)
    if value is not None:
        return value
    related = getattr(obj, relationship, None)
    return related.id if related is not None else None


def _relationship_for(obj, field: str) -> str:
    return {
        "account_id": "account" if isinstance(obj, User) else "owner",
        "consultancy_account_id": "consultancy_account",
    }[field]


def _old_target_id(obj, field: str) -> int | None:
    """Find the organisation an existing row is leaving."""
    relationship_history = inspect(obj).attrs[_relationship_for(obj, field)].history
    if relationship_history.has_changes() and relationship_history.deleted:
        return relationship_history.deleted[0].id
    foreign_key_history = inspect(obj).attrs[field].history
    return foreign_key_history.deleted[0] if foreign_key_history.deleted else None


def _plan_for(account: Account, session: Session) -> Plan | None:
    """Also resolve a plan ID on an account awaiting its first flush."""
    if inspect(account).attrs.plan.history.has_changes():
        return account.plan
    return session.get(Plan, account.plan_id) if account.plan_id is not None else None


def _new_owner(obj) -> Account | None:
    if isinstance(obj, Account):
        return obj.consultancy_account
    return obj.account if isinstance(obj, User) else obj.owner


def _count_new(session, label, model, field, additions, new_account_additions):
    for obj in session.new:
        if not isinstance(obj, model):
            continue
        if isinstance(obj, User) and obj.active is not True:
            continue
        if (target := _target_id(obj, field)) is not None:
            additions[(target, label)] += 1
        elif (owner := _new_owner(obj)) is not None and owner in session.new:
            new_account_additions[(owner, label)] += 1


def _count_dirty(session, label, model, field, additions, removals):
    for obj in session.dirty:
        if not isinstance(obj, model) or obj in session.deleted:
            continue
        history = inspect(obj).attrs[field].history
        relationship_history = inspect(obj).attrs[_relationship_for(obj, field)].history
        if not history.has_changes() and not relationship_history.has_changes():
            continue
        target = _target_id(obj, field)
        old_target = _old_target_id(obj, field)
        if target == old_target:
            continue
        if target is not None:
            additions[(target, label)] += 1
        if old_target is not None:
            removals[(old_target, label)] += 1


def _count_changed_users(session, additions, removals, new_account_additions):
    """Compare each user's persisted and pending active-seat contribution."""
    label = "active users"
    for user in session.dirty.union(session.deleted):
        if not isinstance(user, User):
            continue
        state = inspect(user)
        if user not in session.deleted and not any(
            state.attrs[name].history.has_changes()
            for name in ("active", "account", "account_id")
        ):
            continue
        old = session.execute(
            select(User.account_id, User.active).where(User.id == user.id)
        ).one_or_none()
        if old is None:
            continue
        old_account_id, old_active = old
        new_account_id = _target_id(user, "account_id")
        new_active = user not in session.deleted and user.active is True
        old_seat = old_account_id if old_active is True else None
        new_seat = new_account_id if new_active else None
        if old_seat != new_seat:
            if old_seat is not None:
                removals[(old_seat, label)] += 1
            if new_seat is not None:
                additions[(new_seat, label)] += 1
        if new_active and new_account_id is None and user.account in session.new:
            new_account_additions[(user.account, label)] += 1


def _pending_changes(session: Session):
    """Count rows entering and leaving each organisation in this flush."""
    additions: dict[tuple[int, str], int] = defaultdict(int)
    removals: dict[tuple[int, str], int] = defaultdict(int)
    new_account_additions: dict[tuple[Account, str], int] = defaultdict(int)
    for label, model, field, _ in QUOTAS.values():
        _count_new(session, label, model, field, additions, new_account_additions)
        if model is User:
            _count_changed_users(session, additions, removals, new_account_additions)
            continue
        for obj in session.deleted:
            if (
                isinstance(obj, model)
                and (target := _target_id(obj, field)) is not None
            ):
                removals[(target, label)] += 1
        _count_dirty(session, label, model, field, additions, removals)
    return additions, removals, new_account_additions


def _enforce_new_account_quotas(session: Session, new_account_additions) -> None:
    """Check new organisations before they have an ID to lock or count in SQL."""
    for (account, label), added in new_account_additions.items():
        plan = _plan_for(account, session)
        limit_field = next(
            field for name, _, _, field in QUOTAS.values() if name == label
        )
        limit = getattr(plan, limit_field) if plan is not None else None
        if limit is not None and added > limit:
            raise _quota_error(label, limit, 0)


def _effective_quota_limits(session: Session, account_ids: list[int]):
    """Read persisted limits, preserving plan changes pending in this flush."""
    limit_fields = [field for _, _, _, field in QUOTAS.values()]
    rows = session.execute(
        select(Account.id, Account.plan_id, *(getattr(Plan, f) for f in limit_fields))
        .outerjoin(Plan, Account.plan_id == Plan.id)
        .where(Account.id.in_(account_ids))
    )
    result = {}
    for account_id, plan_id, *values in rows:
        limits = dict(zip(limit_fields, values))
        account = session.identity_map.get(session.identity_key(Account, account_id))
        if account is not None and (
            inspect(account).attrs.plan.history.has_changes()
            or inspect(account).attrs.plan_id.history.has_changes()
        ):
            plan = _plan_for(account, session)
            limits = {
                field: getattr(plan, field) if plan else None for field in limit_fields
            }
        elif plan_id is not None:
            plan = session.identity_map.get(session.identity_key(Plan, plan_id))
            if plan is not None:
                for field in limit_fields:
                    if inspect(plan).attrs[field].history.has_changes():
                        limits[field] = getattr(plan, field)
        result[account_id] = limits
    return result


def _enforce_existing_account_quotas(
    session: Session,
    additions: Mapping[tuple[int, str], int],
    removals: Mapping[tuple[int, str], int],
) -> None:
    """Lock account rows to serialize concurrent additions subject to a quota.

    SELECT FOR NO KEY UPDATE holds each account row until the transaction ends,
    so another quota-limited addition to that organisation waits before counting its usage.
    Ordinary reads are not blocked,
    and neither are inserts of rows that reference the account (which a plain FOR UPDATE would block).

    Additions and removals map ``(account_id, resource_label)`` to the number of resources entering or leaving that account in this flush.
    Resource labels are the first entries in the ``QUOTAS`` values; an absent key means zero.
    Removals are subtracted from persisted usage when checking the additions in the same flush.
    """
    account_ids = sorted(
        {account_id for (account_id, _), added in additions.items() if added}
    )
    # An addition that sees no quota can overlap a plan downgrade;
    # like existing resources on a downgrade, it may remain above the new limit.
    limits = _effective_quota_limits(session, account_ids)
    account_ids = [
        account_id
        for account_id in account_ids
        if account_id in limits
        and any(
            additions.get((account_id, label), 0)
            and limits[account_id][limit_field] is not None
            for label, _, _, limit_field in QUOTAS.values()
        )
    ]
    if not account_ids:
        return
    locked_ids = session.scalars(
        select(Account.id)
        .where(Account.id.in_(account_ids))
        .order_by(Account.id)
        .with_for_update(key_share=True)
    ).all()
    # Re-read the plan after waiting for the lock, since it may have changed.
    limits = _effective_quota_limits(session, locked_ids)
    for resource, (label, _, _, limit_field) in QUOTAS.items():
        for account_id in locked_ids:
            added = additions.get((account_id, label), 0)
            if not added or account_id not in limits:
                continue
            limit = limits[account_id][limit_field]
            if limit is None:
                continue
            current = get_plan_usage(session, account_id, resource)[resource]
            if current + added - removals.get((account_id, label), 0) > limit:
                raise _quota_error(label, limit, current)


@event.listens_for(Session, "before_flush")
def enforce_plan_quotas(session: Session, flush_context, instances) -> None:
    """Apply plan constraints across ORM paths, including recursive asset copies."""
    additions, removals, new_account_additions = _pending_changes(session)
    if new_account_additions:
        _enforce_new_account_quotas(session, new_account_additions)
    if additions:
        _enforce_existing_account_quotas(session, additions, removals)
