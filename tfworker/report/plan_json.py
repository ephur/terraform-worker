"""
A saved plan's changes as terraform's JSON plan, with sensitive values removed.

With the s3 handler's `plan_json` option, each saved plan's JSON is kept
gzipped as `plan.json.gz` in the plan's history folder. Only the format and
terraform versions, `resource_changes` and `output_changes` are kept, and of
those only allow-listed keys; of `importing`, only the import id. A value
terraform marks in `before_sensitive` or `after_sensitive` is replaced with
null on both sides, and both masks become their union, so a reader can show
those values as sensitive.
"""

import gzip
import json
from typing import Any, Dict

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
    importing = change.get("importing")
    if "importing" in change:
        change["importing"] = (
            {"id": importing["id"]}
            if isinstance(importing, dict) and isinstance(importing.get("id"), str)
            else {}
        )
    # a value marked on either side is hidden on both, as terraform's text plan does
    mask = _union(change.get("before_sensitive"), change.get("after_sensitive"))
    for side in ("before", "after"):
        if side in change:
            change[side] = _scrub(change[side], mask)
        if f"{side}_sensitive" in change:
            change[f"{side}_sensitive"] = mask
    return change


def _union(a: Any, b: Any) -> Any:
    """A mask marking everything either `a` or `b` marks."""
    if _empty(a):
        return b
    if _empty(b):
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: _union(a.get(k), b.get(k)) for k in {**a, **b}}
    if isinstance(a, list) and isinstance(b, list):
        longer, shorter = (a, b) if len(a) >= len(b) else (b, a)
        return [
            _union(v, shorter[i]) if i < len(shorter) else v
            for i, v in enumerate(longer)
        ]
    return True


def _empty(mask: Any) -> bool:
    return mask is None or mask is False or mask == {} or mask == []


def _scrub(value: Any, mask: Any) -> Any:
    """`value` with every part that `mask` marks true replaced with null."""
    if _empty(mask):
        return value
    if isinstance(mask, dict) and isinstance(value, dict):
        return {k: _scrub(v, mask.get(k)) for k, v in value.items()}
    if isinstance(mask, list) and isinstance(value, list):
        return [
            _scrub(v, mask[i]) if i < len(mask) else None for i, v in enumerate(value)
        ]
    # true, or a mask whose shape doesn't match the value
    return None
