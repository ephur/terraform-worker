"""
Plan manifests in the projection: the summary columns lists filter on, and
the changed resources of pending plans for address search.
"""

from typing import List, Optional, Tuple

from sqlalchemy import delete
from sqlalchemy.orm import Session
from tfworker.report import PlanManifest

from . import db

# most destructive first, the order the plan page lists them in
ACTIONS = ("replace", "delete", "update", "create", "import", "move")


def action_of(actions: List[str], importing: bool = False, moved: bool = False) -> str:
    """One word for terraform's list of actions on a resource."""
    if "delete" in actions and "create" in actions:
        return "replace"
    if "delete" in actions:
        return "delete"
    if "update" in actions:
        return "update"
    if "create" in actions:
        return "create"
    if importing:
        return "import"
    if moved and actions == ["no-op"]:
        return "move"
    return actions[0] if actions else "no-op"


def columns(manifest: PlanManifest) -> dict:
    changes = manifest.changes
    return {
        "deployment": manifest.deployment,
        "definition": manifest.definition,
        "status": manifest.status,
        "created_at": manifest.created_at,
        "body": manifest.model_dump(mode="json", by_alias=True),
        "run_id": manifest.run_id,
        "storage": manifest.storage,
        "destroy": manifest.destroy,
        "expires_at": manifest.expires_at,
        "base_serial": manifest.base_serial,
        "add_count": changes.add if changes else 0,
        "change_count": changes.change if changes else 0,
        "destroy_count": changes.destroy if changes else 0,
        "import_count": changes.import_ if changes else 0,
        "move_count": changes.move if changes else 0,
        "resource_count": len(changes.resources) if changes else 0,
    }


def resources(manifest: PlanManifest) -> List[Tuple[str, str, Optional[str]]]:
    """(address, action, moved from) for each changed resource, in manifest order."""
    if manifest.changes is None:
        return []
    return [
        (
            rc.address,
            action_of(rc.actions, rc.importing, bool(rc.moved_from)),
            rc.moved_from,
        )
        for rc in manifest.changes.resources
    ]


def project(session: Session, store: str, deployment: str, manifest: PlanManifest):
    """Write the plan's row, and its resource rows while it is pending."""
    values = columns(manifest)
    values["deployment"] = deployment
    row = session.merge(db.Plan(store=store, plan_id=manifest.plan_id, **values))
    session.execute(
        delete(db.PlanResource).where(
            db.PlanResource.store == store,
            db.PlanResource.plan_id == manifest.plan_id,
        )
    )
    if manifest.status == "pending" and manifest.storage != "preview":
        session.add_all(
            db.PlanResource(
                store=store,
                plan_id=manifest.plan_id,
                position=position,
                deployment=deployment,
                address=address[:1024],
                action=action,
                moved_from=moved_from[:1024] if moved_from else None,
            )
            for position, (address, action, moved_from) in enumerate(
                resources(manifest)
            )
        )
    return row
