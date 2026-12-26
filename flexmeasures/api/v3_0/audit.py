from __future__ import annotations

from flask_sqlalchemy.pagination import SelectPagination
from marshmallow import fields, validate, ValidationError
from sqlalchemy import func, or_, select
from werkzeug.exceptions import UnprocessableEntity

from flexmeasures.api.common.schemas.generic_schemas import PaginationSchema
from flexmeasures.api.common.schemas.users import AccountAPIQuerySchema
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.utils.time_utils import as_user_time_isoformat

__all__ = ["AccountAPIQuerySchema", "audit_log_response"]


class AccountAuditlogSchema(PaginationSchema):
    sort_by = fields.Str(
        data_key="sort-by",
        required=False,
        validate=validate.OneOf(["event_datetime"]),
    )


def audit_log_response(account, query_args):
    """Account audit log, paginated like the asset and user audit logs.

    Without a `page` parameter, return the full list (the previous response).
    With one, return the paginated response the audit-log table expects.
    """
    try:
        args = AccountAuditlogSchema().load(query_args)
    except ValidationError as exc:
        raise UnprocessableEntity(str(exc.messages)) from exc
    page = args.get("page")
    per_page = args.get("per_page")
    filter = args.get("filter")
    sort_by = args.get("sort_by")
    sort_dir = args.get("sort_dir")
    query_statement = AuditLog.affected_account_id == account.id
    query = select(AuditLog).filter(query_statement)
    if filter:
        search_terms = filter[0].split(" ")
        query = query.filter(
            or_(
                *[AuditLog.event.ilike(f"%{term}%") for term in search_terms],
                *[
                    AuditLog.active_user_name.ilike(f"%{term}%")
                    for term in search_terms
                ],
            )
        )
    if sort_by is not None and sort_dir is not None:
        valid_sort_columns = {"event_datetime": AuditLog.event_datetime}
        query = query.order_by(
            valid_sort_columns[sort_by].asc()
            if sort_dir == "asc"
            else valid_sort_columns[sort_by].desc()
        )
    if page is None:
        audit_logs = db.session.execute(query).scalars().all()
        return [
            {
                "event": audit_log.event,
                "event_datetime": as_user_time_isoformat(audit_log.event_datetime),
                "active_user_name": audit_log.active_user_name,
                "active_user_id": audit_log.active_user_id,
            }
            for audit_log in audit_logs
        ]
    select_pagination: SelectPagination = db.paginate(
        query, per_page=per_page, page=page
    )
    num_records = db.session.scalar(
        select(func.count(AuditLog.id)).where(query_statement)
    )
    audit_logs_response = [
        {
            "event": audit_log.event,
            "event_datetime": as_user_time_isoformat(audit_log.event_datetime),
            "active_user_name": audit_log.active_user_name,
            "active_user_id": audit_log.active_user_id,
        }
        for audit_log in select_pagination.items
    ]
    return {
        "data": audit_logs_response,
        "num-records": num_records,
        "filtered-records": select_pagination.total,
    }
