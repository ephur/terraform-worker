"""
Where the worker keeps its objects under a deployment's prefix.

Terraform's state stays at ``<definition>/terraform.tfstate``. Everything the
worker adds lives under ``_tfworker/``, split by how long it lives:

- ``live/`` holds objects that are rewritten or removed: status snapshots,
  the pending plan index, plan slots and saved plan files. It grows with the
  number of definitions and pending plans, not with the number of runs.
- ``history/YYYY/MM/`` holds what is kept, such as run records, plan records,
  plan logs and plan JSON, by the month its id was made. Nothing there is
  moved, so a lifecycle rule decides how long history is kept. Plan records
  are rewritten in place as their plan's status changes.

Paths here are relative to ``_tfworker/``.
"""

from typing import Optional

from tfworker.report.ulid import ulid_time

ROOT = "_tfworker"
LIVE = "live"
HISTORY = "history"
# one tag-filtered lifecycle rule per bucket and tag value covers every
# deployment prefix in it
RETENTION_TAG = "tfworker-retention"


def tagging(path: str) -> str:
    """
    The S3 ``Tagging`` value for an object at `path`, or ``""`` for none:
    ``history`` for history, ``plan`` for the live plan objects the worker
    removes once a plan is retired, and none for anything else.
    """
    if path.startswith(f"{HISTORY}/"):
        return f"{RETENTION_TAG}=history"
    if path.startswith((pending(), f"{LIVE}/plans/", f"{LIVE}/slots/")):
        return f"{RETENTION_TAG}=plan"
    return ""


def month(ulid: str) -> str:
    """The ``YYYY/MM`` history partition of a ULID."""
    return ulid_time(ulid).strftime("%Y/%m")


def status(definition: str) -> str:
    return f"{LIVE}/status/{definition}.json"


def run_record(record_id: str) -> str:
    return f"{HISTORY}/{month(record_id)}/runs/{record_id}.json"


def plan_dir(definition: str, plan_id: str) -> str:
    return f"{HISTORY}/{month(plan_id)}/plans/{definition}/{plan_id}"


def plan_record(definition: str, plan_id: str) -> str:
    return f"{plan_dir(definition, plan_id)}/manifest.json"


def pending(definition: Optional[str] = None) -> str:
    """The pending plan index of a definition, or of every definition."""
    return f"{LIVE}/pending/" + (f"{definition}/" if definition else "")


def plan_log(definition: str, plan_id: str) -> str:
    return f"{plan_dir(definition, plan_id)}/plan.log"


def plan_json(definition: str, plan_id: str) -> str:
    return f"{plan_dir(definition, plan_id)}/plan.json.gz"


def plan_file(definition: str, plan_id: str) -> str:
    return f"{LIVE}/plans/{definition}/{plan_id}.tfplan"


def slot(definition: str, run_id: Optional[str] = None) -> str:
    """The pointer naming the plan a run with `run_id` (or none) applies."""
    return f"{LIVE}/slots/{definition}/" + (f"run/{run_id}" if run_id else "default")
