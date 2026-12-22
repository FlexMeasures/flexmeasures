from __future__ import annotations

from flask_classful import FlaskView, route
from flexmeasures.data import db
from webargs.flaskparser import use_kwargs, use_args
from flask_security import current_user, auth_required
from flask_json import as_json
from werkzeug.exceptions import Forbidden
from sqlalchemy import or_, select, func
from flask_sqlalchemy.pagination import SelectPagination

from flexmeasures.auth.policy import (
    user_has_admin_access,
    FlexMeasuresPlatform,
)
from flexmeasures.auth.decorators import permission_required_for_context
from flexmeasures.data.models.annotations import Annotation, get_or_create_annotation
from flexmeasures.data.models.audit_log import AuditLog, truncate_string
from flexmeasures.data.models.user import Account, AccountRole, Plan, User
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.services.accounts import (
    create_account,
    get_accounts,
    get_audit_log_records,
)
from flexmeasures.api.common.responses import unprocessable_entity
from flexmeasures.api.common.utils.api_utils import refuse_annotation_end_change
from flexmeasures.api.common.schemas.users import AccountIdField
from flexmeasures.data.schemas.account import (
    AccountSchema,
    AccountCreateSchema,
    AccountPatchSchema,
)
from flexmeasures.data.schemas.annotations import AnnotationSchema
from flexmeasures.utils.time_utils import as_user_time_isoformat, server_now
from flexmeasures.api.common.schemas.users import AccountAPIQuerySchema

"""
API endpoints to manage accounts.

DELETE is not accessible via the API, but as a CLI function.
"""

# Instantiate schemas outside of endpoint logic to minimize response time
account_schema = AccountSchema()
accounts_schema = AccountSchema(many=True)
partial_account_schema = AccountPatchSchema()
account_create_schema = AccountCreateSchema()
annotation_schema = AnnotationSchema()


def log_consultancy_move(
    account: Account, old_consultancy_id: int | None, new_consultancy_id: int | None
):
    """Record a change of an account's consultancy on its old and its new consultancy account.

    A consultant further up the chain may move an account to another consultancy, or detach it.
    The consultancy that loses it can then no longer read the account's own audit log.
    """
    consultancies = [
        db.session.get(Account, consultancy_id) if consultancy_id else None
        for consultancy_id in (old_consultancy_id, new_consultancy_id)
    ]
    old_name, new_name = (
        repr(c.name) if c is not None else "no consultancy" for c in consultancies
    )
    move = f"Client organisation {account.name!r} (ID {account.id}) moved from {old_name} to {new_name}"
    for consultancy in consultancies:
        if consultancy is not None:
            db.session.add(
                AuditLog(
                    event_datetime=server_now(),
                    event=truncate_string(move, 500),
                    active_user_id=current_user.id,
                    active_user_name=current_user.username,
                    affected_account_id=consultancy.id,
                )
            )


class AccountAPI(FlaskView):
    route_base = "/accounts"
    trailing_slash = False
    decorators = [auth_required()]

    @route("", methods=["GET"])
    @use_kwargs(AccountAPIQuerySchema, location="query")
    @as_json
    def index(
        self,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        role: AccountRole | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Accounts; List all accounts accessible to the current user.
        ---
        get:
          summary: List all accounts accessible to the current user.
          description: |
            This endpoint returns all accounts the current user has access to.
            Accessible accounts include the user's own account, accounts for which the user is a consultant, and all accounts if the user has admin privileges.

            The endpoint supports pagination of the account list using the `page` and `per-page` (legacy alias: `per_page`) query parameters.
              - If the `page` parameter is not provided, all accounts are returned, without pagination information. The result will be a list of accounts.
              - If a `page` parameter is provided, the response will be paginated, showing a specific number of accounts per page as defined by `per-page` (default is 10).
              - If a search 'filter' such as 'solar "ACME corp"' is provided, the response will filter out accounts where each search term is either present in their name.
              The response schema for pagination is inspired by [DataTables](https://datatables.net/manual/server-side#Returned-data)

          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              schema: AccountAPIQuerySchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_account:
                      summary: One account being returned (no pagination requested)
                      value:
                        - id: 1
                          name: Test Account
                          account_roles: [1, 3]
                          consultancy_account_id: 2
                          primary_color: '#1a3443'
                          secondary_color: '#f1a122'
                          logo_url: 'https://example.com/logo.png'
                    paginated_accounts:
                      summary: A paginated list of accounts being returned
                      value:
                        data:
                          - id: 1
                            name: Test Account
                            account_roles: [1, 3]
                            consultancy_account_id: 2
                            primary_color: '#1a3443'
                            secondary_color: '#f1a122'
                            logo_url: 'https://example.com/logo.png'
                        num-records: 1
                        filtered-records: 1
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Accounts
        """
        if user_has_admin_access(current_user, "read"):
            accounts = get_accounts()
        else:
            accounts = [current_user.account] + (
                current_user.account.get_all_client_accounts()
                if "consultant" in current_user.roles
                else []
            )

        query = select(Account).filter(Account.id.in_([a.id for a in accounts]))

        if role is not None:
            query = query.filter(Account.account_roles.contains(role))

        if filter:
            search_terms = filter[0].split(" ")
            query = query.filter(
                or_(*[Account.name.ilike(f"%{term}%") for term in search_terms])
            )

        if sort_by is not None and sort_dir is not None:
            # Joining both assets and users yields a row per asset-user pair,
            # so count distinct IDs, or each count would be multiplied by the other.
            valid_sort_columns = {
                "id": Account.id,
                "name": Account.name,
                "assets": func.count(GenericAsset.id.distinct()),
                "users": func.count(User.id.distinct()),
            }
            sort_column = valid_sort_columns[sort_by]

            query = query.join(GenericAsset, isouter=True).join(User, isouter=True)
            # The account ID breaks ties, so pages neither repeat nor skip accounts.
            query = query.group_by(Account.id).order_by(
                sort_column.asc() if sort_dir == "asc" else sort_column.desc(),
                Account.id,
            )

        if page:
            select_pagination: SelectPagination = db.paginate(
                query, per_page=per_page, page=page
            )

            accounts_response: list = []
            for account in select_pagination.items:
                user_count_query = select(func.count(User.id)).where(
                    User.account_id == account.id
                )
                asset_count_query = select(func.count(GenericAsset.id)).where(
                    GenericAsset.account_id == account.id
                )
                user_count = db.session.execute(user_count_query).scalar()
                asset_count = db.session.execute(asset_count_query).scalar()
                accounts_response.append(
                    {
                        **account_schema.dump(account),
                        "user_count": user_count,
                        "asset_count": asset_count,
                    }
                )

            response = {
                "data": accounts_response,
                "num-records": len(accounts),
                "filtered-records": select_pagination.total,
            }
        else:
            response = accounts_schema.dump(db.session.scalars(query).all(), many=True)

        return response, 200

    @route("", methods=["POST"])
    @use_args(account_create_schema, arg_name="account_data")
    @permission_required_for_context(
        "edit-account",
        ctx_loader=FlexMeasuresPlatform.init,
    )
    @as_json
    def post(self, account_data: dict):
        """
        .. :quickref: Accounts; Create an account.
        ---
        post:
          summary: Create a new account.
          description: |
            Create a new account with a required name.

            - Admin users can create accounts.
            - Consultant users can create accounts only if their account has the
              {{CONSULTANCY_ACCOUNT_ROLE}} account role.
            - For consultant users, the newly created account is automatically
              linked to their own account as consultancy account.

          security:
            - ApiKeyAuth: []
          requestBody:
            description: Account fields for creation.
            required: true
            content:
              application/json:
                schema: AccountCreateSchema
                example:
                  name: New Customer Account
                  consultancy-account-id: 2
          responses:
            201:
              description: PROCESSED
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Accounts
        """

        context = "via the API or UI"
        consultancy_account_id = account_data.get("consultancy_account_id")
        if consultancy_account_id is not None:
            consultancy_account = db.session.get(Account, consultancy_account_id)
            context += (
                f" as client of organisation '{consultancy_account.name}': "
                f"{consultancy_account.id}"
            )
        account = create_account(context=context, **account_data)
        db.session.commit()

        return account_schema.dump(account), 201

    @route("/<id>", methods=["GET"])
    @use_kwargs({"account": AccountIdField(data_key="id")}, location="path")
    @permission_required_for_context("read", ctx_arg_name="account")
    @as_json
    def get(self, id: int, account: Account):
        """
        .. :quickref: Accounts; Fetch a given account.
        ---
        get:
          summary: Fetch one account.
          description: |
            This endpoint retrieves a single account, given its ID in the path.
            Access is restricted: only admins, consultants, and users belonging to the account itself are authorized to use this endpoint.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the account to retrieve.
              required: true
              schema:
                type: integer
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  example:
                    id: 1
                    name: Test Account
                    account_roles: [1, 3]
                    consultancy_account_id: 2
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, or UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Accounts
        """

        return account_schema.dump(account), 200

    @route("/<id>", methods=["PATCH"])
    @use_args(partial_account_schema)
    @use_kwargs({"account": AccountIdField(data_key="id")}, location="path")
    @permission_required_for_context("edit-account", ctx_arg_name="account")
    @as_json
    def patch(self, account_data: dict, id: int, account: Account):
        """
        .. :quickref: Accounts; Update an account.
        ---
        patch:
          summary: Update an existing account.
          description: |
            This endpoint updates the details for an existing account.
            The account's account-admins, its consultants and admins may update it; its other users may only read it.

            In the JSON body, sent in only the fields you want to update.

            **Restrictions on Fields:**
            - The **id** field is read-only and cannot be updated.
            - The **consultancy-account-id** field can be edited by admins. Non-admin users can only set it to their
              own account, or to one of their client accounts (at any depth) with the {{CONSULTANCY_ACCOUNT_ROLE}}
              account role, and only if their own account has the {{CONSULTANCY_ACCOUNT_ROLE}} account role and they
              have the consultant or account-admin user role.
            - The **plan_id** field can only be edited by admins, and cannot be set to a legacy plan.
            - The **account_roles** field can only be changed by admins.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the account to update.
              required: true
              schema:
                type: integer
          requestBody:
            description: Account data to be updated.
            required: true
            content:
              application/json:
                schema: AccountPatchSchema
                example:
                  name: Test Account Updated
                  account_roles: [1, 3]
                  primary_color: '#1a3443'
                  secondary_color: '#f1a122'
                  logo_url: 'https://example.com/logo.png'
                  consultancy-account-id: 2
          responses:
            200:
              description: UPDATED (The entire updated account object is returned)
              content:
                application/json:
                  example:
                    id: 1
                    name: Test Account Updated
                    account_roles: [1, 3]
                    primary_color: '#1a3443'
                    secondary_color: '#f1a122'
                    logo_url: 'https://example.com/logo.png'
                    consultancy_account_id: 2
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, or UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY (e.g., trying to update 'consultancy-account-id' to a non-existing account)
          tags:
            - Accounts
        """

        # A legacy plan keeps applying to the account already on it (the account edit form
        # resends the current plan_id, and saving unrelated fields must keep working),
        # but is no longer handed out to any other account.
        new_plan_id = account_data.get("plan_id")
        if new_plan_id is not None and new_plan_id != account.plan_id:
            new_plan = db.session.get(Plan, new_plan_id)
            if new_plan is not None and new_plan.legacy:
                return unprocessable_entity(
                    {
                        "plan_id": [
                            f"Plan '{new_plan.name}' has been retired and can no longer be assigned."
                        ]
                    }
                )

        # Prevent consultancy cycles: the new consultancy must not be the account
        # itself or one of its current client accounts (at any depth).
        new_consultancy_id = account_data.get("consultancy_account_id")
        if (
            new_consultancy_id is not None
            and new_consultancy_id != account.consultancy_account_id
        ):
            new_consultancy = db.session.get(Account, new_consultancy_id)
            if new_consultancy is not None and (
                new_consultancy.id == account.id
                or any(
                    client.id == new_consultancy.id
                    for client in account.get_all_client_accounts()
                )
            ):
                return unprocessable_entity(
                    {
                        "consultancy-account-id": [
                            "Setting this consultancy would create a cycle in the consultancy chain."
                        ]
                    }
                )

        # Track modified fields
        fields_to_check = [
            "name",
            "primary_color",
            "secondary_color",
            "logo_url",
            "consultancy_account_id",
            "plan_id",
            "attributes",
            "account_roles",
        ]

        modified_fields = {}
        for field in fields_to_check:
            if field not in account_data:
                continue
            old_value = getattr(account, field)
            new_value = account_data[field]
            if field == "account_roles":
                old_value = sorted(role.name for role in old_value)
                new_value = sorted(role.name for role in new_value)
            if old_value != new_value:
                modified_fields[field] = (old_value, new_value)

        # Account roles decide what an organisation may do (e.g. the Consultancy role lets
        # its users create client accounts), so only admins may change them.
        # Resending the current roles (in any order) is fine.
        if "account_roles" in modified_fields and not user_has_admin_access(
            current_user, "update"
        ):
            raise Forbidden(
                "Only platform administrators may change the roles of an organisation."
            )

        # Compile modified fields with their old and new values before updating.
        changes = "; ".join(
            f"{field}: {old_value!r} -> {new_value!r}"
            for field, (old_value, new_value) in modified_fields.items()
        )

        for k, v in account_data.items():
            setattr(account, k, v)

        # Add Audit log only when values actually changed.
        if modified_fields:
            account_audit_log = AuditLog(
                event_datetime=server_now(),
                event=truncate_string(f"Organisation updated: {changes}", 500),
                active_user_id=current_user.id,
                active_user_name=current_user.username,
                affected_account_id=account.id,
            )
            db.session.add(account_audit_log)

        if "consultancy_account_id" in modified_fields:
            log_consultancy_move(account, *modified_fields["consultancy_account_id"])
        db.session.commit()
        return account_schema.dump(account), 200

    @route("/<id>/auditlog", methods=["GET"])
    @use_kwargs({"account": AccountIdField(data_key="id")}, location="path")
    @permission_required_for_context(
        "read",
        ctx_arg_name="account",
        pass_ctx_to_loader=True,
        ctx_loader=AuditLog.account_table_acl,
    )
    @as_json
    def auditlog(self, id: int, account: Account):
        """
        .. :quickref: Accounts; Get the history of actions for a specific account.
        ---
        get:
          summary: Get the history of actions for a specific account.
          description: |
            This endpoint retrieves a log of historical actions and events associated with the account, identified by its ID.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the account whose history is being requested.
              required: true
              schema:
                type: integer
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: array
                    items:
                      type: object
                      properties:
                        event:
                          type: string
                          description: Description of the action or event that occurred.
                        event_datetime:
                          type: string
                          format: date-time
                          description: Timestamp when the event occurred, in the timezone of the requesting user.
                        active_user_id:
                          type: integer
                          description: The ID of the user who performed the action.
                  examples:
                    account_history_list:
                      summary: A list of account history events
                      value:
                        - event: 'User test user deleted'
                          event_datetime: '2021-01-01T00:00:00+01:00'
                          active_user_id: 1
                        - event: 'Account name changed to "New Corp"'
                          event_datetime: '2021-01-02T10:30:00+01:00'
                          active_user_id: 5
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, or UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Accounts
        """
        audit_logs = get_audit_log_records(account)
        audit_logs = [
            {
                "event": log.event,
                "event_datetime": as_user_time_isoformat(log.event_datetime),
                "active_user_id": log.active_user_id,
            }
            for log in audit_logs
        ]
        return audit_logs, 200

    @route("/<id>/annotations", methods=["POST"])
    @use_kwargs({"account": AccountIdField(data_key="id")}, location="path")
    @use_args(annotation_schema)
    @permission_required_for_context("annotate", ctx_arg_name="account")
    def post_annotation(self, annotation: Annotation, id: int, account: Account):
        """
        .. :quickref: Accounts; Add an annotation to an account.
        ---
        post:
          summary: Creates a new account annotation.
          description: |
            This endpoint creates a new :ref:`annotation <annotations>` on an account.

            Posting an annotation that already exists (same content, start, prior, type and source) returns it with status 200.
            With a prior, a different end changes the end of the existing annotation, if this server allows overwriting data (FLEXMEASURES_ALLOW_DATA_OVERWRITE).
            Otherwise, the request is refused with status 409.
            Without a prior, a different end creates a separate annotation.
            An annotation is one event, shared by every organisation, asset and sensor it is linked to, so its new end shows on all of them.
            Changing its end therefore needs permission to annotate each of them; otherwise, the request is refused with status 403 and nothing changes.
            To keep separate events apart, give them a distinct content, for example by including the asset name.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the account to register the annotation on.
              required: true
              schema:
                type: integer
          requestBody:
            content:
              application/json:
                schema: AnnotationSchema
          responses:
            200:
              description: OK
            201:
              description: PROCESSED
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            409:
              description: CONFLICT
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Accounts
            - Annotations
        """

        # Use get_or_create to handle duplicates gracefully
        annotation, is_new = get_or_create_annotation(annotation)
        if not is_new:
            refusal = refuse_annotation_end_change(annotation, annotated=account)
            if refusal is not None:
                db.session.rollback()
                return refusal

        # Link annotation to account
        if annotation not in account.annotations:
            account.annotations.append(annotation)

        db.session.commit()

        # Return appropriate status code
        status_code = 201 if is_new else 200
        return annotation_schema.dump(annotation), status_code
