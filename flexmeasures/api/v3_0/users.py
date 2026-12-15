from __future__ import annotations
from flask_classful import FlaskView, route
from marshmallow import fields, Schema, validate
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, select, func, or_
from flask_sqlalchemy.pagination import SelectPagination
from webargs.flaskparser import use_kwargs, use_args
from flask_security import current_user, auth_required
from flask_security.recoverable import send_reset_password_instructions
from flask_json import as_json
from werkzeug.exceptions import Forbidden, UnprocessableEntity
from flexmeasures.auth.policy import (
    can_manage_user_with_roles,
    can_modify_role,
    check_access,
)

from flexmeasures.data.models.audit_log import AuditLog, truncate_string
from flexmeasures.data.models.user import User as UserModel, Account
from flexmeasures.api.common.schemas.users import AccountIdField, UserIdField
from flexmeasures.api.common.utils.api_utils import get_accessible_accounts
from flexmeasures.data.queries.users import query_users_by_search_terms
from flexmeasures.data.schemas.account import AccountSchema
from flexmeasures.data.schemas.users import UserSchema
from flexmeasures.data.services.automation_status import (
    automations_run_by,
    commit_refreshed_automation_statuses,
)
from flexmeasures.data.services.users import (
    InvalidFlexMeasuresUser,
    reset_password,
    remove_cookie_and_token_access,
    send_email_change_notice,
    set_random_password,
)
from flexmeasures.auth.decorators import permission_required_for_context
from flexmeasures.data import db
from flexmeasures.utils.time_utils import server_now
from flexmeasures.api.common.schemas.generic_schemas import PaginationSchema

"""
API endpoints to manage users.

Both POST (to create) and DELETE are not accessible via the API, but as CLI functions.
"""

# Instantiate schemas outside of endpoint logic to minimize response time
user_schema = UserSchema()
users_schema = UserSchema(many=True)
partial_user_schema = UserSchema(partial=True)
account_schema = AccountSchema()


class AuthRequestSchema(Schema):
    include_refresh_token = fields.Bool(
        data_key="include-refresh-token",
        attribute="include-refresh-token",
        load_default=False,
        metadata={
            "description": "Also issue a rotating refresh token and access-token expires-in (seconds).",
            "example": True,
        },
    )
    email = fields.Str(
        required=True, metadata={"description": "The user's email address."}
    )
    password = fields.Str(
        required=True, metadata={"description": "The user's password."}
    )


class UserAuditlogSchema(PaginationSchema):
    sort_by = fields.Str(
        data_key="sort-by",
        required=False,
        validate=validate.OneOf(
            ["username", "email", "event_datetime", "lastLogin", "lastSeen"]
        ),
    )


class UserAPIQuerySchema(PaginationSchema):
    legacy_field_aliases = {
        **PaginationSchema.legacy_field_aliases,
        "account_id": "account",
    }

    sort_by = fields.Str(
        data_key="sort-by",
        required=False,
        validate=validate.OneOf(["id", "username", "email", "lastLogin", "lastSeen"]),
    )
    account = AccountIdField(data_key="account", required=False)
    include_inactive = fields.Bool(load_default=False)


class UserId(Schema):
    user = UserIdField(required=False, data_key="id")


class UserAPI(FlaskView):
    route_base = "/users"
    trailing_slash = False
    decorators = [auth_required()]

    @route("", methods=["GET"])
    @use_kwargs(UserAPIQuerySchema, location="query")
    @as_json
    def index(
        self,
        account: Account = None,
        include_inactive: bool = False,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Users; List users.
        ---
        get:
          summary: List users.
          description: |
            This endpoint returns all accessible users.
            By default, only active users are returned.
            The `account` query parameter (legacy alias: `account_id`) can be used to filter the users of
            a given account.
            The `include_inactive` query parameter can be used to also fetch
            inactive users.
            Accessible users are users in the same account as the current user.
            Only admins can use this endpoint to fetch users from a different account (by using the `account` query parameter).
          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              schema: UserAPIQuerySchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_user:
                      description:
                        An example of one user being returned
                      value:
                        data:
                        - active: true
                          email: test_prosumer@seita.nl
                          account_id: 13
                          account:
                            account_roles: []
                            consultancy_account_id: null
                            id: 29
                            logo_url: null
                            name: AutoZoomAccount
                            primary_color: null
                            secondary_color: null
                          flexmeasures_roles: [1, 3]
                          id: 1
                          timezone: Europe/Amsterdam
                          username: Test Prosumer User
                          last_login_at: "2022-05-09T10:47:13.410321"
                          last_seen_at: "2022-05-09T10:47:13.410321"
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        if account is not None:
            check_access(account, "read")
            accounts = [account]
        else:
            accounts = get_accessible_accounts()

        filter_statement = UserModel.account_id.in_([a.id for a in accounts])

        if include_inactive is False:
            filter_statement = and_(filter_statement, UserModel.active.is_(True))

        query = query_users_by_search_terms(
            search_terms=filter, filter_statement=filter_statement
        )

        if sort_by is not None and sort_dir is not None:
            valid_sort_columns = {
                "id": UserModel.id,
                "username": UserModel.username,
                "email": UserModel.email,
                "lastLogin": UserModel.last_login_at,
                "lastSeen": UserModel.last_seen_at,
            }
            sort_column = valid_sort_columns[sort_by]
            # Users who never logged in (or were never seen) come last in either direction,
            # and the user ID breaks ties, so pages neither repeat nor skip users.
            query = query.order_by(
                (
                    sort_column.asc() if sort_dir == "asc" else sort_column.desc()
                ).nulls_last(),
                UserModel.id,
            )

        if page is not None:
            num_records = db.session.scalar(
                select(func.count(UserModel.id)).where(filter_statement)
            )
            paginated_users: SelectPagination = db.paginate(
                query, per_page=per_page, page=page
            )

            users_response: list = [
                {
                    **user_schema.dump(user),
                    "account": account_schema.dump(user.account),
                    "flexmeasures_roles": [
                        role.name for role in user.flexmeasures_roles
                    ],
                    "last_login_at": (
                        user.last_login_at.isoformat()
                        if user.last_login_at is not None
                        else None
                    ),
                    "last_seen_at": (
                        user.last_seen_at.isoformat()
                        if user.last_seen_at is not None
                        else None
                    ),
                }
                for user in paginated_users.items
            ]
            response: dict | list = {
                "data": users_response,
                "num-records": num_records,
                "filtered-records": paginated_users.total,
            }
        else:
            users = db.session.execute(query).scalars().all()
            response = [
                {
                    **user_schema.dump(user),
                    "account": account_schema.dump(user.account),
                    "flexmeasures_roles": [
                        role.name for role in user.flexmeasures_roles
                    ],
                    "last_login_at": (
                        user.last_login_at.isoformat()
                        if user.last_login_at is not None
                        else None
                    ),
                    "last_seen_at": (
                        user.last_seen_at.isoformat()
                        if user.last_seen_at is not None
                        else None
                    ),
                }
                for user in users
            ]

        return response, 200

    @route("", methods=["POST"])
    @use_args(
        {
            "email": fields.Email(required=True),
            "username": fields.Str(required=True),
            "account": AccountIdField(required=True, data_key="account_id"),
        }
    )
    @permission_required_for_context(
        "manage-users", ctx_arg_pos=1, ctx_arg_name="account"
    )
    def post(self, user_data):
        """
        .. :quickref: Users; Create new user
        ---
        post:
          summary: Create new user
          description: |
            This endpoint creates a new user.

            The following fields are required:
            - email
            - username
            - account_id

            Other attributes/fields such as password and roles can be assigned or reset later.
          security:
            - ApiKeyAuth: []
          requestBody:
            content:
              application/json:
                schema:
                  type: object
                  properties:
                    email:
                      type: string
                      example: "test_user@seita.nl"
                    username:
                      type: string
                      example: "Test User"
                    account_id:
                      type: integer
                      example: 1
          responses:
            201:
              description: CREATED
              content:
                application/json:
                  schema: UserSchema
                  examples:
                    single_user:
                      description:
                        An example of one user being returned
                      value:
                        data:
                        - active: true
                          email: test_user@seita.nl
                          account_id: 1
                          flexmeasures_roles: [1, 3]
                          id: 1
                          timezone: Europe/Amsterdam
                          username: Test User
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        from flexmeasures.data.services.users import create_user

        try:
            created_user = create_user(
                username=user_data["username"],
                email=user_data["email"],
                account_name=user_data["account"].name,
                # This will be set to a random password below
                password=user_data["email"],
            )
        except InvalidFlexMeasuresUser as exc:
            # For instance, an email address whose domain accepts no mail.
            raise UnprocessableEntity(str(exc)) from exc
        set_random_password(created_user)
        send_reset_password_instructions(created_user)
        db.session.commit()
        return user_schema.dump(created_user), 201

    @route("/<id>")
    @use_kwargs(UserId, location="path")
    @permission_required_for_context("read", ctx_arg_name="user")
    @as_json
    def get(self, id: int, user: UserModel):
        """
        .. :quickref: Users; Fetch a user
        ---
        get:
          summary: Get a user
          description: |
            This endpoint gets a user.
            Only admins or the members of the same account can use this endpoint.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              schema: UserId
              description: ID of the user to get.
              required: true
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema: UserSchema
                  examples:
                    single_user:
                      summary: Single user response
                      value:
                        data:
                          active: true
                          email: test_prosumer@seita.nl
                          account_id: 1
                          flexmeasures_roles: [1, 3]
                          id: 1
                          timezone: Europe/Amsterdam
                          username: Test Prosumer User
                          last_login_at: "2022-05-09T10:47:13.410321"
                          last_seen_at: "2022-05-09T10:47:13.410321"
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        return user_schema.dump(user), 200

    @route("/<id>", methods=["PATCH"])
    @use_kwargs(partial_user_schema)
    @use_kwargs(UserId, location="path")
    @as_json
    def patch(self, id: int, user: UserModel, **user_data):  # noqa C901
        """
        .. :quickref: Users; Update a user
        ---
        patch:
          summary: Update a user.
          description: |
            This endpoint sets data for an existing user.
            It has to be used by the user themselves, admins, consultant or account-admins (of the same account).
            Any subset of user fields can be sent.
            If the user is not an (account-)admin, they can only edit a few of their own fields.
            User role updates require explicit permission for every role being added or removed, generally by a user with a higher access level than the role being updated. Unsupported, unknown, or otherwise unresolved roles are denied.
            Changing another user's email address or active status requires having (or being allowed to add and remove) each of their roles,
            so an account-admin cannot change these fields of an admin. When the email address changes, the previous address is notified.

            The following fields are not allowed to be updated at all:
            - id
            - account_id
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the user to update.
              schema: UserId
          requestBody:
            content:
              application/json:
                schema: UserSchema
                examples:
                  update_active:
                    value:
                      active: false
          responses:
            200:
              description: UPDATED
              content:
                application/json:
                  schema: UserSchema
                  examples:
                    single_user:
                      description: An example of one user being returned
                      value:
                        data:
                        - active: true
                          email: test_prosumer@seita.nl
                          account_id: 1
                          flexmeasures_roles: [1, 3]
                          id: 1
                          timezone: Europe/Amsterdam
                          username: Test Prosumer User
                          last_login_at: "2022-05-09T10:47:13.410321"
                          last_seen_at: "2022-05-09T10:47:13.410321"
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        check_access(
            user, "edit-profile" if current_user.id == user.id else "manage-users"
        )
        allowed_fields = [
            "email",
            "username",
            "active",
            "timezone",
            "flexmeasures_roles",
        ]
        audit_event = ""  # we audit-log relevant changes
        old_email = None
        for k, v in [(k, v) for k, v in user_data.items() if k in allowed_fields]:
            if current_user.id == user.id and k in ("active", "flexmeasures_roles"):
                raise Forbidden(
                    "Users who edit themselves cannot edit security-sensitive fields."
                )
            if (
                k in ("email", "active")
                and getattr(user, k) != v
                and current_user.id != user.id
                and not can_manage_user_with_roles(current_user, user)
            ):
                raise Forbidden(
                    f"You are not allowed to change the {k} of a user with roles you do not have."
                )
            # if flexmeasures_roles is not empty, check if the user can modify the role
            if k == "flexmeasures_roles" and (v or len(v) == 0):
                current_roles = set(user.flexmeasures_roles)
                new_roles = set(v)

                roles_being_removed = current_roles - new_roles
                for role in roles_being_removed:
                    if not can_modify_role(current_user, [role], user):
                        raise Forbidden(
                            f"You are not allowed to remove ({role.name}) role from this user."
                        )
                if roles_being_removed:
                    audit_event += f"Removed role(s): [{','.join(sorted(r.name for r in roles_being_removed))}]. "

                roles_being_added = new_roles - current_roles
                for role in roles_being_added:
                    if not can_modify_role(current_user, [role], user):
                        raise Forbidden(
                            f"You are not allowed to add ({role.name}) role to this user."
                        )
                if roles_being_added:
                    audit_event += f"Added role(s): [{','.join(sorted(r.name for r in roles_being_added))}]. "

            old_value = getattr(user, k)
            setattr(user, k, v)
            if k == "active" and v is False:
                remove_cookie_and_token_access(user)
            if k == "active" and old_value != v:
                audit_event += f"Active status changed from '{old_value}' to '{v}'. "
            if k == "email" and old_value != v:
                old_email = old_value
                audit_event += f"Email changed from '{old_value}' to '{v}'. "
        if audit_event:
            user_audit_log = create_user_audit_log(audit_event, user)
            db.session.add(user_audit_log)
        db.session.add(user)
        try:
            db.session.flush()
        except IntegrityError as ie:
            db.session.rollback()
            return (
                dict(message="Duplicate user already exists", detail=ie._message()),
                400,
            )
        if old_email is not None:
            # commit only if the previous address could be told about the change
            send_email_change_notice(user, old_email)
        db.session.commit()
        if any(k in user_data for k in ("active", "flexmeasures_roles", "username")):
            # Whether the automations that run as this user can run follows from their roles and whether they are active,
            # and their status names them. This comes after the commit, as working it out may roll back the session.
            commit_refreshed_automation_statuses(
                automations_run_by([user.id]), after=f"user {user.id} was edited"
            )
        return user_schema.dump(user), 200

    @route("/<id>/password-reset", methods=["PATCH"])
    @use_kwargs(UserId, location="path")
    @permission_required_for_context("reset-password", ctx_arg_name="user")
    @as_json
    def reset_user_password(self, id: int, user: UserModel):
        """
        .. :quickref: Users; Password reset
        ---
        patch:
          summary: Password reset
          description: |
            Reset the user's password, and send them instructions on how to reset the password.
            This endpoint is useful from a security standpoint, in case of worries the password might be compromised.
            It sets the current password to something random, invalidates cookies and auth tokens,
            and also sends an email for resetting the password to the user.

            Users can reset their own passwords. Only admins can use this endpoint to reset passwords of other users.
            Resetting another user's password requires having (or being allowed to add and remove) each of their roles.
          parameters:
            - in: path
              name: id
              required: true
              schema: UserId
              description: ID of the user to reset the password for.
          responses:
            200:
              description: PROCESSED
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        if current_user.id != user.id and not can_manage_user_with_roles(
            current_user, user
        ):
            raise Forbidden(
                "You are not allowed to reset the password of a user with roles you do not have."
            )
        reset_password(user)
        # commit only if sending instructions worked, as well
        db.session.commit()

    @route("/<id>/auditlog")
    @use_kwargs(UserId, location="path")
    @permission_required_for_context(
        "read",
        ctx_arg_name="user",
        pass_ctx_to_loader=True,
        ctx_loader=AuditLog.user_table_acl,
    )
    @use_kwargs(UserAuditlogSchema, location="query")
    @as_json
    def auditlog(
        self,
        id: int,
        user: UserModel,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Users; Get history of user actions.
        ---
        get:
          summary: Get history of user actions.
          description: |
            The endpoint is paginated and supports search filters.
              - If the `page` parameter is not provided, all audit logs are returned paginated by `per-page` (legacy alias: `per_page`, default is 10).
              - If a `page` parameter is provided, the response will be paginated, showing a specific number of audit logs per page as defined by `per-page` (default is 10).
              - If `sort-by` (field name, legacy alias: `sort_by`) and `sort-dir` ("asc" or "desc", legacy alias: `sort_dir`) are provided, the list will be sorted.
              - If a search 'filter' is provided, the response will filter out audit logs where each search term is either present in the event or active user name.
                The response schema for pagination is inspired by https://datatables.net/manual/server-side
          parameters:
            - in: path
              name: id
              required: true
              schema: UserId
              description: ID of the user to get the audit log for.
            - in: query
              name: kwargs
              schema: UserAuditlogSchema
          security:
            - ApiKeyAuth: []
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    paginated_response:
                      value:
                        data:
                          - event: 'User test user deleted'
                            event_datetime: '2021-01-01T00:00:00'
                            active_user_name: 'Test user'
                        num-records: 1
                        filtered-records: 1
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Users
        """
        query_statement = AuditLog.affected_user_id == user.id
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

            response = [
                {
                    "event": audit_log.event,
                    "event_datetime": audit_log.event_datetime.isoformat(),
                    "active_user_name": audit_log.active_user_name,
                    "active_user_id": audit_log.active_user_id,
                }
                for audit_log in audit_logs
            ]
        else:
            select_pagination: SelectPagination = db.paginate(
                query, per_page=per_page, page=page
            )

            num_records = db.session.scalar(
                select(func.count(AuditLog.id)).where(query_statement)
            )

            audit_logs_response = [
                {
                    "event": audit_log.event,
                    "event_datetime": audit_log.event_datetime.isoformat(),
                    "active_user_name": audit_log.active_user_name,
                    "active_user_id": audit_log.active_user_id,
                }
                for audit_log in select_pagination.items
            ]

            response = {
                "data": audit_logs_response,
                "num-records": num_records,
                "filtered-records": select_pagination.total,
            }

        return response, 200


def create_user_audit_log(audit_event: str, user: UserModel):
    """
    Create audit log entry for changes on the user
    """
    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = (
            current_user.id,
            current_user.username,
        )
    return AuditLog(
        event_datetime=server_now(),
        event=truncate_string(
            f"Updated user {user.username!r} (ID: {user.id}): {audit_event.strip()}",
            500,
        ),
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
        affected_account_id=user.account_id,
    )
