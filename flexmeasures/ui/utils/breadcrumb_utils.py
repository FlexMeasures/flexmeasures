from __future__ import annotations

from sqlalchemy import select
from flexmeasures import Sensor, Asset, Account
from flexmeasures.data.models.user import User
from flexmeasures.utils.flexmeasures_inflection import human_sorted
from flask import url_for, current_app
from flask_security.core import current_user

from flexmeasures.ui.utils.auth_utils import user_can_access
from flexmeasures.utils.connector_admin import connectors_of_asset

# How an asset the viewer may not read is shown, e.g. a parent asset in another organisation (asset trees may span organisations).
ANOTHER_ORGANISATION = "(another organisation)"


def viewer_may_read(entity) -> bool:
    """Whether the logged-in user may read this asset (or other entity).

    Without a logged-in user (e.g. in a CLI command or a test), nothing is hidden;
    the UI's pages all need a login.
    """
    if current_user is None or current_user.is_anonymous:
        return True
    return user_can_access(entity, "read")


def get_breadcrumb_info(
    entity: Sensor | Asset | Account | User | None, current_page: str = None
) -> dict:
    breadcrumb = {
        "ancestors": get_ancestry(entity),
        "siblings": get_siblings(entity),
        "views": [],
    }

    if entity is not None and isinstance(entity, Asset):
        # Add additional Views CTAs for Assets
        try:
            breadcrumb["current_asset_view"] = current_page
            breadcrumb["views"] = [
                {
                    "url": url_for("AssetCrudUI:context", id=entity.id),
                    "name": "Context",
                    "type": "Asset",
                },
                {
                    "url": url_for("AssetCrudUI:graphs", id=entity.id),
                    "name": "Graphs",
                    "type": "Asset",
                },
                {
                    "url": url_for("AssetCrudUI:properties", id=entity.id),
                    "name": "Properties",
                    "type": "Asset",
                },
                {
                    "url": url_for("AssetCrudUI:auditlog", id=entity.id),
                    "name": "Audit Log",
                    "type": "Asset",
                },
                {
                    "url": url_for("AssetCrudUI:status", id=entity.id),
                    "name": "Status",
                    "type": "Asset",
                },
                {
                    "url": url_for("AssetCrudUI:automations", id=entity.id),
                    "name": "Automations",
                    "type": "Asset",
                },
            ]
            # Few assets have a connector of their own, so the others do not list the page.
            if connectors_of_asset(entity.id):
                breadcrumb["views"].append(
                    {
                        "url": url_for("AssetCrudUI:connectors", id=entity.id),
                        "name": "Connectors",
                        "type": "Asset",
                    }
                )

        except Exception as e:
            print("Error in updating breadcrumb variables:", e)

    return breadcrumb


def get_ancestry(entity: Sensor | Asset | Account | User | None) -> list[dict]:
    """
    Return a list of ancestors meta data, with URLs for their pages, their name and type.
    This function calls itself recursively to go up the ancestral tree, up to the account.
    This function also allows customization for assets and sensors (for this, set "breadcrumb_ancestry" attribute).
    """
    custom_ancestry = None
    if entity is not None and not isinstance(entity, (Account, User)):
        custom_ancestry = entity.get_attribute("breadcrumb_ancestry")
    if custom_ancestry is not None and isinstance(custom_ancestry, list):
        # Append current Asset to the custom ancestry breadcrumb
        if entity is not None and isinstance(entity, Asset):
            current_entity_info = {
                "url": url_for("AssetCrudUI:get", id=entity.id),
                "name": entity.name,
                "type": "Asset",
            }
            custom_ancestry.append(current_entity_info)
        return custom_ancestry

    # Public account
    if entity is None:
        return [{"url": None, "name": "PUBLIC", "type": "Account"}]

    # account
    if isinstance(entity, Account):
        return [
            {
                "url": url_for("AccountCrudUI:get", account_id=entity.id),
                "name": entity.name,
                "type": "Account",
            }
        ]

    # user
    if isinstance(entity, User):
        current_entity_info = [
            {
                "url": url_for("UserCrudUI:get", id=entity.id),
                "name": entity.username,
                "type": "User",
            }
        ]
        return get_ancestry(entity.account) + current_entity_info

    # sensor
    if isinstance(entity, Sensor):
        current_entity_info = [
            {
                "url": url_for("SensorUI:get", id=entity.id),
                "name": entity.name,
                "type": "Sensor",
            }
        ]

        return get_ancestry(entity.generic_asset) + current_entity_info

    # asset
    if isinstance(entity, Asset):
        current_entity_info = [
            {
                "url": url_for("AssetCrudUI:get", id=entity.id),
                "name": entity.name,
                "type": "Asset",
            }
        ]

        # asset without parent
        if entity.parent_asset is None:
            return get_ancestry(entity.owner) + current_entity_info
        # asset with a parent the viewer may not read (in another organisation): show nothing about it, or above it
        if not viewer_may_read(entity.parent_asset):
            return [
                {"url": None, "name": ANOTHER_ORGANISATION, "type": "Asset"}
            ] + current_entity_info
        # asset with parent
        return get_ancestry(entity.parent_asset) + current_entity_info

    return []


def get_siblings(entity: Sensor | Asset | Account | User | None) -> list[dict]:
    """
    Return a list of siblings meta data, with URLs for their pages, name and type.
    This function also allows customization (for this, set "breadcrumb_siblings" attribute).
    """
    custom_siblings = None
    if entity is not None and not isinstance(entity, (Account, User)):
        custom_siblings = entity.get_attribute("breadcrumb_siblings")
    if custom_siblings is not None and isinstance(custom_siblings, list):
        return custom_siblings
    siblings = []
    if isinstance(entity, Account):
        from flexmeasures.auth.policy import user_has_admin_access

        session = current_app.db.session
        if user_has_admin_access(current_user, "read"):
            sibling_accounts = session.scalars(select(Account)).all()
        else:
            sibling_accounts = [current_user.account] + (
                current_user.account.get_all_client_accounts()
                if "consultant" in current_user.roles
                else []
            )
        # Only show siblings (dropdown) when there is more than one accessible account
        if len(sibling_accounts) > 1:
            siblings = [
                {
                    "url": url_for("AccountCrudUI:get", account_id=account.id),
                    "name": account.name,
                    "type": "Account",
                }
                for account in sibling_accounts
            ]
    if isinstance(entity, User):
        # Show other users in the same account as siblings (enables dropdown navigation)
        account_users = entity.account.users if entity.account else []
        if len(account_users) > 1:
            siblings = [
                {
                    "url": url_for("UserCrudUI:get", id=u.id),
                    "name": u.username,
                    "type": "User",
                }
                for u in account_users
            ]
    if isinstance(entity, Sensor):
        siblings = [
            {
                "url": url_for("SensorUI:get", id=sensor.id),
                "name": sensor.name,
                "type": "Sensor",
            }
            for sensor in entity.generic_asset.sensors
        ]
    if isinstance(entity, Asset):
        if entity.parent_asset is not None:
            sibling_assets = entity.parent_asset.child_assets
        elif entity.owner is not None:
            session = current_app.db.session
            sibling_assets = session.scalars(
                select(Asset).filter(
                    Asset.parent_asset_id.is_(None), Asset.owner == entity.owner
                )
            ).all()
        else:
            session = current_app.db.session
            sibling_assets = session.scalars(
                select(Asset).filter(
                    Asset.account_id.is_(None), Asset.parent_asset_id.is_(None)
                )
            ).all()

        # Leave out siblings the viewer may not read (children of the same parent may be in other organisations)
        siblings = [
            {
                "url": url_for("AssetCrudUI:get", id=asset.id),
                "name": asset.name,
                "type": "Asset",
            }
            for asset in sibling_assets
            if asset.id == entity.id or viewer_may_read(asset)
        ]
    siblings = human_sorted(siblings, attr="name")
    return siblings
