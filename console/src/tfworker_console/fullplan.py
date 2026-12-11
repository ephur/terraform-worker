"""
A saved plan's JSON as an attribute diff, for the full plan view.

Values come from the redacted JSON the worker keeps: anything terraform marks
sensitive is null there and shows as ``(sensitive value)``, and values
terraform can't know until apply show as ``(known after apply)``. Each line is
a list of (class, text) segments, so templates only escape and style them.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# lines shown for one resource or output before the rest are cut
MAX_LINES = 400
# order of the action groups, as on the plan summary
ACTIONS = ("replace", "delete", "update", "create", "import", "read")
REASONS = {
    "replace_because_tainted": "tainted",
    "replace_because_cannot_update": "can't update in place",
    "replace_by_request": "replace requested",
    "replace_by_triggers": "replace_triggered_by",
    "delete_because_no_resource_config": "no longer in configuration",
    "delete_because_no_module": "its module is gone",
    "delete_because_wrong_repetition": "count or for_each changed",
    "delete_because_count_index": "index past count",
    "delete_because_each_key": "key not in for_each",
    "read_because_config_unknown": "configuration known after apply",
    "read_because_dependency_pending": "a dependency has changes",
}
Segment = Tuple[str, str]
_ABSENT = object()


@dataclass
class Line:
    # add, del, chg, sens or ctx
    kind: str
    segments: List[Segment]


@dataclass
class Change:
    address: str
    action: str
    why: str
    lines: List[Line] = field(default_factory=list)
    hidden: int = 0
    cut: int = 0


@dataclass
class FullPlan:
    resources: List[Change]
    outputs: List[Change]

    def groups(self) -> List[Tuple[str, List[Change]]]:
        """Resource changes by action, in the summary's order."""
        return [
            (action, [c for c in self.resources if c.action == action])
            for action in ACTIONS
            if any(c.action == action for c in self.resources)
        ]


def action_of(actions: List[str], importing: bool = False) -> Optional[str]:
    if sorted(actions) == ["create", "delete"]:
        return "replace"
    if actions in (["create"], ["delete"], ["update"], ["read"]):
        return actions[0]
    return "import" if importing else None


def build(plan: Dict[str, Any], all_attributes: bool = False) -> FullPlan:
    resources = []
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        actions = list(change.get("actions") or [])
        action = action_of(actions, bool(change.get("importing")))
        if action is None or rc.get("mode") == "data" and action != "read":
            continue
        resources.append(
            _change(rc.get("address", "?"), action, actions, change, all_attributes)
        )
        reason = REASONS.get(rc.get("action_reason") or "", rc.get("action_reason"))
        if reason:
            resources[-1].why += f" · {reason}"
    outputs = []
    for name, change in sorted((plan.get("output_changes") or {}).items()):
        action = action_of(list(change.get("actions") or []))
        if action in ("create", "delete", "update"):
            outputs.append(
                _change(f"output.{name}", action, [action], change, all_attributes)
            )
    return FullPlan(resources=resources, outputs=outputs)


def _change(address, action, actions, change, all_attributes) -> Change:
    renderer = _Renderer(
        all_attributes,
        [tuple(p) for p in change.get("replace_paths") or [] if isinstance(p, list)],
    )
    before = change.get("before") if action in ("delete", "update", "replace") else None
    after = change.get("after") if action != "delete" else None
    has = (action in ("delete", "update", "replace"), action != "delete")
    result = Change(address=address, action=action, why=", ".join(actions))
    if action == "import":
        result.why = "import"
    elif address.startswith("output."):
        renderer.node("= ", before, after, has, change, (), 0)
    else:
        result.hidden, shown = renderer.block(before, after, has, change, (), depth=0)
        if action in ("update", "replace"):
            result.why += f" · {shown} attribute{'' if shown == 1 else 's'}"
    forced = sorted({str(p[0]) for p in renderer.forced_paths if p})
    if forced:
        names = ", ".join(f"`{name}`" for name in forced)
        result.why += f" · because {names} force{'s' if len(forced) == 1 else ''} it"
    result.lines = renderer.lines[:MAX_LINES]
    result.cut = max(0, len(renderer.lines) - MAX_LINES)
    return result


def _at(mask: Any, key: Any) -> Any:
    if mask is True:
        return True
    if isinstance(mask, dict):
        return mask.get(key)
    if isinstance(mask, list) and isinstance(key, int) and key < len(mask):
        return mask[key]
    return None


def _sub(change: Dict[str, Any], key: Any) -> Dict[str, Any]:
    return {
        mask: _at(change.get(mask), key)
        for mask in ("after_unknown", "before_sensitive", "after_sensitive")
    }


def _value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class _Renderer:
    def __init__(self, all_attributes: bool, replace_paths: List[tuple]):
        self.all = all_attributes
        self.replace_paths = set(replace_paths)
        self.forced_paths: set = set()
        self.lines: List[Line] = []

    def _force(self, path: tuple, segments: List[Segment]) -> List[Segment]:
        if path in self.replace_paths:
            self.forced_paths.add(path)
            return segments + [("force", "forces replacement")]
        return segments

    def block(self, before, after, has, change, path, depth) -> Tuple[int, int]:
        """Render a map's or object's children; (unchanged hidden, changed shown)."""
        keys = []
        for side in (before, after, change.get("after_unknown")):
            if isinstance(side, dict):
                keys += [k for k in side if k not in keys]
        width = max((len(str(k)) for k in keys), default=0)
        hidden = shown = 0
        for key in sorted(keys, key=str):
            b = before.get(key, _ABSENT) if isinstance(before, dict) else _ABSENT
            a = after.get(key, _ABSENT) if isinstance(after, dict) else _ABSENT
            if a is _ABSENT and _at(change.get("after_unknown"), key):
                a = None
            prefix = f"{str(key).ljust(width)} = "
            if self.node(prefix, b, a, has, _sub(change, key), path + (key,), depth):
                shown += 1
            elif all(has):
                hidden += 1
        return hidden, shown

    def node(self, prefix, b, a, has, change, path, depth) -> bool:
        """Render one value; whether it changed. Unchanged values only with all."""
        has = (has[0] and b is not _ABSENT, has[1] and a is not _ABSENT)
        b = None if b is _ABSENT else b
        a = None if a is _ABSENT else a
        unknown = change.get("after_unknown")
        sensitive = change.get("before_sensitive") is True or (
            change.get("after_sensitive") is True
        )
        if (
            has == (False, False)
            or not sensitive
            and unknown is not True
            and ((not has[0] or b is None) and (not has[1] or a is None))
        ):
            return False
        indent = ("k", "    " * depth + prefix)
        if sensitive or unknown is True:
            old = ("v-sens", "(sensitive value)") if sensitive else ("v-old", _value(b))
            new = ("v-unk", "(known after apply)") if unknown is True else old
            if sensitive and unknown is not True:
                new = ("v-sens", "(sensitive value)")
            kind = "sens" if sensitive and all(has) else self._kind(has)
            segments = [indent] + (
                [old, ("", " → "), new]
                if all(has) and new != old
                else [new if has[1] else old]
            )
            self.lines.append(Line(kind, self._force(path, segments)))
            return True
        if isinstance(a if has[1] else b, (dict, list)) and (
            not all(has) or type(a) is type(b)
        ):
            return self._container(indent, b, a, has, change, path, depth)
        if all(has) and a == b:
            if self.all:
                self.lines.append(Line("ctx", [indent, ("v-ctx", _value(a))]))
            return False
        if all(has):
            segments = [indent, ("v-old", _value(b)), ("", " → "), ("v-new", _value(a))]
        else:
            segments = [
                indent,
                ("v-new" if has[1] else "v-old", _value(a if has[1] else b)),
            ]
        self.lines.append(Line(self._kind(has), self._force(path, segments)))
        return True

    def _container(self, indent, b, a, has, change, path, depth) -> bool:
        start = len(self.lines)
        is_map = isinstance(a if has[1] else b, dict)
        if is_map:
            hidden, shown = self.block(b, a, has, change, path, depth + 1)
            noun = "attribute"
        else:
            hidden, shown = self._list(b or [], a or [], has, change, path, depth + 1)
            noun = "element"
        open_, close = ("{", "}") if is_map else ("[", "]")
        if not all(has) and not shown:
            line = [indent, ("", open_ + close)]
            self.lines.append(Line(self._kind(has), self._force(path, line)))
            return True
        if not shown and not (self.all and hidden):
            del self.lines[start:]
            return False
        kind = self._kind(has) if shown else "ctx"
        head = Line(kind, self._force(path, [indent, ("", open_)]))
        self.lines.insert(start, head)
        pad = "    " * (depth + 1)
        if hidden and not self.all:
            s = "" if hidden == 1 else "s"
            self.lines.append(
                Line("ctx", [("v-ctx", f"{pad}# {hidden} unchanged {noun}{s} hidden")])
            )
        end = "ctx" if all(has) else kind
        self.lines.append(Line(end, [("", "    " * depth + close)]))
        return bool(shown)

    def _list(self, b, a, has, change, path, depth) -> Tuple[int, int]:
        if all(has) and len(a) == len(b):
            hidden = shown = 0
            for i in range(len(a)):
                if self.node("", b[i], a[i], has, _sub(change, i), path + (i,), depth):
                    shown += 1
                else:
                    hidden += 1
            return hidden, shown
        shown = 0
        for i, item in enumerate(b if has[0] else []):
            if not has[1] or item not in a:
                sub = {"before_sensitive": _at(change.get("before_sensitive"), i)}
                shown += self.node("", item, _ABSENT, has, sub, path + (i,), depth)
        unknown = change.get("after_unknown")
        for i, item in enumerate(a if has[1] else []):
            if not has[0] or item not in b or _at(unknown, i):
                shown += self.node(
                    "", _ABSENT, item, has, _sub(change, i), path + (i,), depth
                )
        kept = len(a) - sum(1 for i, x in enumerate(a) if x not in b or _at(unknown, i))
        return (max(kept, 0) if all(has) else 0), shown

    @staticmethod
    def _kind(has) -> str:
        return {(True, True): "chg", (False, True): "add", (True, False): "del"}[has]
