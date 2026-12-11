"""
Where the worker keeps its objects under a deployment's prefix.

Terraform's state stays at ``<definition>/terraform.tfstate``. Everything the
worker adds lives under ``_tfworker/``, split by how long it lives:

- ``live/`` holds small objects that are rewritten or removed: status
  snapshots, the pending plan index, plan slots and plan files. It grows with
  the number of definitions and pending plans, not with the number of runs.
- ``history/YYYY/MM/`` holds run records and each plan's manifest and logs,
  by the month the id was made. Nothing there is moved, so one lifecycle
  rule on ``history/`` decides how long history is kept.

Paths here are relative to ``_tfworker/``.
"""

from datetime import datetime, timezone

ROOT = "_tfworker"
LIVE = "live"
HISTORY = "history"

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid_time(ulid: str) -> datetime:
    """When a ULID was made; ValueError when `ulid` is not one."""
    if len(ulid) != 26:
        raise ValueError(f"{ulid!r} is not a ULID")
    value = 0
    for char in ulid[:10].upper():
        index = _ALPHABET.find(char)
        if index < 0:
            raise ValueError(f"{ulid!r} is not a ULID")
        value = value * 32 + index
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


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


def plan_log(definition: str, plan_id: str) -> str:
    return f"{plan_dir(definition, plan_id)}/plan.log"


def plan_file(definition: str, plan_id: str) -> str:
    return f"{LIVE}/plans/{definition}/{plan_id}.tfplan"


def pending(definition: str = None) -> str:
    """The pending plan index of a definition, or of every definition."""
    return f"{LIVE}/pending/" + (f"{definition}/" if definition else "")


def slot(definition: str, run_id: str = None) -> str:
    """The pointer naming the plan a run with `run_id` (or none) applies."""
    return f"{LIVE}/slots/{definition}/" + (f"run/{run_id}" if run_id else "default")
