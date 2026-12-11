"""
A saved plan's changes as terraform's JSON plan, with sensitive values removed.

With the s3 handler's `plan_json` option, each saved plan's JSON is kept at
`<prefix>/_tfworker/plan-json/<definition>/<plan_id>.json.gz`, gzipped. Only
the format and terraform versions, `resource_changes` and `output_changes`
are kept, and of those only keys known to carry no values beyond the ones
terraform's masks cover. Every value terraform marks in `before_sensitive` or
`after_sensitive` is replaced with null; the masks stay, so a reader can show
those values as sensitive.
"""

import gzip
import json
from typing import Any, Dict

PLAN_JSON_DIR = "_tfworker/plan-json"
PLAN_JSON_SUFFIX = ".json.gz"
# keys of a resource change and of a change object that hold no values
# beyond those the sensitive masks cover
_RESOURCE_KEYS = (
    "address",
    "previous_address",
    "module_address",
    "mode",
    "type",
    "name",
    "index",
    "deposed",
    "provider_name",
    "action_reason",
)
_CHANGE_KEYS = (
    "actions",
    "before",
    "after",
    "after_unknown",
    "before_sensitive",
    "after_sensitive",
    "replace_paths",
    "importing",
)


def plan_json_key(prefix: str, definition: str, plan_id: str) -> str:
    return f"{prefix}/{PLAN_JSON_DIR}/{definition}/{plan_id}{PLAN_JSON_SUFFIX}"


def redact(plan: Dict[str, Any]) -> Dict[str, Any]:
    """The plan's resource and output changes, sensitive values replaced with null."""
    if not isinstance(plan, dict):
        raise ValueError("a JSON plan is an object")
    kept: Dict[str, Any] = {
        key: plan[key] for key in ("format_version", "terraform_version") if key in plan
    }
    changes = plan.get("resource_changes")
    kept["resource_changes"] = [
        {
            **{k: rc[k] for k in _RESOURCE_KEYS if k in rc},
            "change": _change(rc.get("change")),
        }
        for rc in (changes if isinstance(changes, list) else [])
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
    change = {k: change[k] for k in _CHANGE_KEYS if k in change}
    for side in ("before", "after"):
        mask = change.get(f"{side}_sensitive")
        if side in change:
            change[side] = _scrub(change[side], mask)
    return change


def _scrub(value: Any, mask: Any) -> Any:
    """`value` with every part that `mask` marks true replaced with null."""
    if mask is None or mask is False or mask == {} or mask == []:
        return value
    if isinstance(mask, dict) and isinstance(value, dict):
        return {k: _scrub(v, mask.get(k)) for k, v in value.items()}
    if isinstance(mask, list) and isinstance(value, list):
        return [
            _scrub(v, mask[i]) if i < len(mask) else None for i, v in enumerate(value)
        ]
    # true, or a mask whose shape doesn't match the value
    return None
