"""
A saved plan's changes as terraform's JSON plan, with sensitive values removed.

With the s3 handler's `plan_json` option, each saved plan's JSON is kept at
`<prefix>/_tfworker/plan-json/<definition>/<plan_id>.json.gz`, gzipped. Only
the format and terraform versions, `resource_changes` and `output_changes`
are kept. Every value terraform marks in `before_sensitive` or
`after_sensitive` is replaced with null; the masks stay, so a reader can show
those values as sensitive.
"""

import gzip
import json
from typing import Any, Dict

PLAN_JSON_DIR = "_tfworker/plan-json"
PLAN_JSON_SUFFIX = ".json.gz"
# generated_config is HCL terraform writes for an import, values included
_DROPPED_CHANGE_KEYS = ("generated_config",)


def plan_json_key(prefix: str, definition: str, plan_id: str) -> str:
    return f"{prefix}/{PLAN_JSON_DIR}/{definition}/{plan_id}{PLAN_JSON_SUFFIX}"


def redact(plan: Dict[str, Any]) -> Dict[str, Any]:
    """The plan's resource and output changes, sensitive values replaced with null."""
    kept: Dict[str, Any] = {
        key: plan[key] for key in ("format_version", "terraform_version") if key in plan
    }
    kept["resource_changes"] = [
        {**rc, "change": _change(rc.get("change"))}
        for rc in plan.get("resource_changes") or []
        if isinstance(rc, dict)
    ]
    outputs = plan.get("output_changes")
    kept["output_changes"] = {
        name: _change(change)
        for name, change in (outputs.items() if isinstance(outputs, dict) else [])
        if isinstance(change, dict)
    }
    return kept


def encode(plan: Dict[str, Any]) -> bytes:
    return gzip.compress(
        json.dumps(plan, separators=(",", ":")).encode(), compresslevel=6, mtime=0
    )


def decode(body: bytes) -> Dict[str, Any]:
    return json.loads(gzip.decompress(body))


def _change(change: Any) -> Dict[str, Any]:
    if not isinstance(change, dict):
        return {}
    change = {k: v for k, v in change.items() if k not in _DROPPED_CHANGE_KEYS}
    for side in ("before", "after"):
        mask = change.get(f"{side}_sensitive")
        if side in change:
            change[side] = _scrub(change[side], mask)
    return change


def _scrub(value: Any, mask: Any) -> Any:
    """`value` with every part that `mask` marks true replaced with null."""
    if mask is None or mask is False:
        return value
    if isinstance(mask, dict) and isinstance(value, dict):
        return {k: _scrub(v, mask.get(k)) for k, v in value.items()}
    if isinstance(mask, list) and isinstance(value, list):
        return [
            _scrub(v, mask[i] if i < len(mask) else None) for i, v in enumerate(value)
        ]
    if isinstance(mask, (dict, list)) and not mask:
        return value
    # true, or a mask whose shape doesn't match the value
    return None
