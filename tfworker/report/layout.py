"""
Where the worker keeps its objects under a deployment's prefix.

Terraform's state stays at ``<definition>/terraform.tfstate``. Everything the
worker adds lives under ``_tfworker/``, split by how long it lives:

- ``live/`` holds small objects that are rewritten or removed, such as status
  snapshots. It grows with the number of definitions, not with the number of
  runs.
- ``history/YYYY/MM/`` holds what is written once and kept, such as run
  records, by the month its id was made. Nothing there is moved, so one
  lifecycle rule on ``history/`` decides how long history is kept.

Paths here are relative to ``_tfworker/``.
"""

from tfworker.report.ulid import ulid_time

ROOT = "_tfworker"
LIVE = "live"
HISTORY = "history"
# one tag-filtered lifecycle rule per bucket expires history for every
# deployment prefix in it
RETENTION_TAG = ("tfworker-retention", "history")


def tagging(path: str) -> str:
    """The S3 ``Tagging`` value for an object at `path`, or ``""`` for none."""
    if path.startswith(f"{HISTORY}/"):
        return "=".join(RETENTION_TAG)
    return ""


def month(ulid: str) -> str:
    """The ``YYYY/MM`` history partition of a ULID."""
    return ulid_time(ulid).strftime("%Y/%m")


def status(definition: str) -> str:
    return f"{LIVE}/status/{definition}.json"


def run_record(record_id: str) -> str:
    return f"{HISTORY}/{month(record_id)}/runs/{record_id}.json"
