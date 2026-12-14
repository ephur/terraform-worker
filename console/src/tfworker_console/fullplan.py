"""
A saved plan's JSON as an attribute diff, for the full plan view.

Values come from the redacted JSON the worker keeps: anything terraform marks
sensitive is null there and shows as ``(sensitive value)``, and values
terraform can't know until apply show as ``(known after apply)``. Each line is
a list of (class, text) segments, so templates only escape and style them.

The JSON comes from a bucket, so any shape is tolerated: an entry that can't
be read is left out, and a change that can't be rendered says so.
"""

import json
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import IntEnum
from typing import Any, Dict, List, Optional, Tuple

# lines shown for one resource or output; rendering stops past it
MAX_LINES = 400
# nesting rendered line by line; deeper values are shown on one line
MAX_DEPTH = 24
# characters of one value shown
MAX_TEXT = 2000
# a list diff past this many element comparisons shows removed and added
MAX_MATCH = 250_000
# order of the action groups, as on the plan summary
ACTIONS = ("replace", "delete", "forget", "update", "create", "import", "read", "move")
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
SENSITIVE = ("v-sens", "(sensitive value)")
UNKNOWN = ("v-unk", "(known after apply)")
Segment = Tuple[str, str]
_ABSENT = object()
# the path of a removed list element, which no replace path names
_GONE = (_ABSENT,)


class State(IntEnum):
    """What rendering a value found, from least to most."""

    NOTHING = 0  # null or absent on every side
    SAME = 1
    # sensitive on both sides: redaction leaves nothing to compare
    UNKNOWABLE = 2
    CHANGED = 3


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
    cut: bool = False
    moved_from: Optional[str] = None


@dataclass
class FullPlan:
    resources: List[Change]
    outputs: List[Change]
    # resource changes past the build limit, left out of resources
    more: int = 0

    def groups(self) -> List[Tuple[str, List[Change]]]:
        """Resource changes by action, in the summary's order."""
        return [
            (action, [c for c in self.resources if c.action == action])
            for action in ACTIONS
            if any(c.action == action for c in self.resources)
        ]


def action_of(
    actions: List[str], importing: bool = False, moved: bool = False
) -> Optional[str]:
    if sorted(actions) in (["create", "delete"], ["create", "forget"]):
        return "replace"
    if actions in (["create"], ["delete"], ["update"], ["read"], ["forget"]):
        return actions[0]
    if importing:
        return "import"
    return "move" if moved and actions == ["no-op"] else None


def build(
    plan: Any, all_attributes: bool = False, limit: Optional[int] = None
) -> FullPlan:
    """
    The plan's changes, resources in the summary's order. With `limit`, only
    that many resource changes are rendered and the rest are counted in `more`.
    """
    plan = plan if isinstance(plan, dict) else {}
    found = []
    for rc in _dicts(plan.get("resource_changes")):
        change = rc.get("change") if isinstance(rc.get("change"), dict) else {}
        actions = _strings(change.get("actions"))
        address = rc.get("address") if isinstance(rc.get("address"), str) else "?"
        moved = rc.get("previous_address")
        moved = moved if isinstance(moved, str) and moved not in ("", address) else None
        importing = isinstance(change.get("importing"), dict)
        action = action_of(actions, importing, moved is not None)
        if action is None or rc.get("mode") == "data" and action != "read":
            continue
        found.append((action, actions, change, rc, address, moved))
    found.sort(key=lambda f: ACTIONS.index(f[0]))
    keep = found if limit is None else found[:limit]
    resources = []
    for action, actions, change, rc, address, moved in keep:
        result = _change(address, action, actions, change, all_attributes, False)
        reason = rc.get("action_reason")
        if isinstance(reason, str) and reason:
            result.why += f" · {REASONS.get(reason, reason)}"
        if action == "move":
            result.why = f"moved from {moved} · no changes"
        elif moved:
            result.why += f" · moved from {moved}"
        result.moved_from = moved
        resources.append(result)
    outputs = []
    changes = plan.get("output_changes")
    for name, change in sorted((changes if isinstance(changes, dict) else {}).items()):
        change = change if isinstance(change, dict) else {}
        action = action_of(_strings(change.get("actions")))
        if action in ("create", "delete", "update"):
            address = f"output.{name}"
            outputs.append(
                _change(address, action, [action], change, all_attributes, True)
            )
    return FullPlan(resources=resources, outputs=outputs, more=len(found) - len(keep))


def _dicts(value: Any) -> List[Dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _strings(value: Any) -> List[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _change(address, action, actions, change, all_attributes, output) -> Change:
    given = change.get("replace_paths")
    paths = [
        tuple(p)
        for p in (given if isinstance(given, list) else [])
        if isinstance(p, list) and all(isinstance(s, (str, int)) for s in p)
    ]
    renderer = _Renderer(all_attributes, paths)
    shows_before = action in ("delete", "forget", "update", "replace")
    shows_after = action not in ("delete", "forget")
    before = change.get("before") if shows_before else None
    after = change.get("after") if shows_after else None
    has = (shows_before, shows_after)
    result = Change(address=address, action=action, why=", ".join(actions))
    try:
        if output:
            renderer.node("= ", before, after, has, change, (), 0)
        elif action not in ("import", "move"):
            counts = renderer.block(before, after, has, change, (), 0)
            result.hidden = counts[State.SAME]
            if action in ("update", "replace"):
                shown = counts[State.CHANGED]
                result.why += f" · {shown} attribute{'' if shown == 1 else 's'}"
    except _Full:
        result.cut = True
    except (RecursionError, TypeError, ValueError):
        renderer.lines.append(Line("ctx", [("v-ctx", "# could not be shown")]))
    importing = change.get("importing")
    if isinstance(importing, dict):
        id_ = importing.get("id")
        result.why = "import" if action == "import" else result.why + " · import"
        result.why += f" {id_}" if isinstance(id_, str) and id_ else ""
    forced = sorted({str(p[0]) for p in paths if p})
    if forced:
        names = ", ".join(f"`{name}`" for name in forced)
        result.why += f" · because {names} force{'s' if len(forced) == 1 else ''} it"
    result.lines = renderer.lines
    return result


def _at(mask: Any, key: Any) -> Any:
    if mask is True:
        return True
    if isinstance(mask, dict) and isinstance(key, str):
        return mask.get(key)
    if isinstance(mask, list) and isinstance(key, int) and key < len(mask):
        return mask[key]
    return None


def _any(mask: Any) -> bool:
    """Whether a mask marks anything."""
    if mask is True:
        return True
    if isinstance(mask, dict):
        return any(_any(m) for m in mask.values())
    if isinstance(mask, list):
        return any(_any(m) for m in mask)
    return False


def _sub(change: Dict[str, Any], key: Any) -> Dict[str, Any]:
    return {
        mask: _at(change.get(mask), key)
        for mask in ("after_unknown", "before_sensitive", "after_sensitive")
    }


def _key(value: Any) -> str:
    """A type-strict, key-order-free identity for comparing values."""
    return json.dumps(value, sort_keys=True)


def _shape(value: Any) -> str:
    return (
        "map"
        if isinstance(value, dict)
        else ("list" if isinstance(value, list) else "value")
    )


def _value(value: Any) -> str:
    return _clip(json.dumps(value, ensure_ascii=False))


def _clip(text: str) -> str:
    if len(text) <= MAX_TEXT:
        return text
    return f"{text[:MAX_TEXT]}… ({len(text) - MAX_TEXT} more characters)"


def _compact(value: Any, mask: Any = None, unknown: Any = None) -> str:
    """A value on one line, with masked parts named."""
    return _clip(_one_line(value, mask, unknown))


def _one_line(value: Any, mask: Any = None, unknown: Any = None) -> str:
    if mask is True:
        return SENSITIVE[1]
    if unknown is True:
        return UNKNOWN[1]
    if isinstance(value, dict):
        late = unknown if isinstance(unknown, dict) else {}
        value = {**value, **{k: None for k in late if k not in value and late[k]}}
        items = (
            f"{json.dumps(k)}: {_one_line(v, _at(mask, k), _at(unknown, k))}"
            for k, v in value.items()
        )
        return "{" + ", ".join(items) + "}"
    if isinstance(value, list):
        items = (
            _one_line(v, _at(mask, i), _at(unknown, i)) for i, v in enumerate(value)
        )
        return "[" + ", ".join(items) + "]"
    return json.dumps(value, ensure_ascii=False)


def _kind(has) -> str:
    return {(True, True): "chg", (False, True): "add", (True, False): "del"}[has]


class _Full(Exception):
    """The change has more lines than are shown."""


class _Renderer:
    def __init__(self, all_attributes: bool, replace_paths: List[tuple]):
        self.all = all_attributes
        self.replace_paths = set(replace_paths)
        self.lines: List[Line] = []

    def add(self, kind: str, segments: List[Segment], path: tuple = _GONE) -> None:
        if len(self.lines) >= MAX_LINES:
            raise _Full()
        if path in self.replace_paths:
            segments = segments + [("force", "forces replacement")]
        self.lines.append(Line(kind, segments))

    def block(self, before, after, has, change, path, depth) -> Dict[State, int]:
        """Render a map's or object's children, counting them by state."""
        keys: Dict[str, None] = {}
        for side in (before, after, change.get("after_unknown")):
            if isinstance(side, dict):
                keys.update(dict.fromkeys(k for k in side if isinstance(k, str)))
        width = max((len(k) for k in keys), default=0)
        counts = {state: 0 for state in State}
        for key in sorted(keys):
            b = before.get(key, _ABSENT) if isinstance(before, dict) else _ABSENT
            a = after.get(key, _ABSENT) if isinstance(after, dict) else _ABSENT
            prefix = f"{key.ljust(width)} = "
            sub = _sub(change, key)
            counts[self.node(prefix, b, a, has, sub, path + (key,), depth)] += 1
        return counts

    def node(self, prefix, b, a, has, change, path, depth, element=False) -> State:
        """
        Render one value, saying what was found. Unchanged values only with all.
        A null attribute is left out; a null list `element` is shown.
        """
        unknown = change.get("after_unknown")
        b_sens = change.get("before_sensitive") is True
        a_sens = change.get("after_sensitive") is True
        if a is _ABSENT and unknown is True:
            a = None
        elif a is _ABSENT and _any(unknown):
            a = {} if isinstance(unknown, dict) else []
        has = (
            has[0] and b is not _ABSENT and (b is not None or b_sens or element),
            has[1]
            and a is not _ABSENT
            and (a is not None or a_sens or unknown is True or element),
        )
        if has == (False, False):
            return State.NOTHING
        indent = ("k", "    " * depth + prefix)
        if b_sens or a_sens or unknown is True or depth >= MAX_DEPTH:
            return self._whole(indent, b, a, has, change, path)
        if all(has) and _shape(a) != _shape(b):
            self.node(prefix, b, _ABSENT, (True, False), change, _GONE, depth)
            self.node(prefix, _ABSENT, a, (False, True), change, path, depth)
            return State.CHANGED
        if _shape(a if has[1] else b) != "value":
            return self._container(indent, b, a, has, change, path, depth)
        if all(has) and _key(a) == _key(b):
            if self.all:
                self.add("ctx", [indent, ("v-ctx", _value(a))])
            return State.SAME
        if all(has):
            values = [("v-old", _value(b)), ("", " → "), ("v-new", _value(a))]
        else:
            values = [("v-new", _value(a)) if has[1] else ("v-old", _value(b))]
        self.add(_kind(has), [indent] + values, path)
        return State.CHANGED

    def _whole(self, indent, b, a, has, change, path) -> State:
        """A value on one line: sensitive, unknown or nested too deep."""
        unknown = change.get("after_unknown")
        b_mask = change.get("before_sensitive")
        a_mask = change.get("after_sensitive")
        old = new = None
        if has[0]:
            old = SENSITIVE if b_mask is True else ("v-old", _compact(b, b_mask))
        if unknown is True:
            new = UNKNOWN
        elif a_mask is True:
            new = SENSITIVE
        elif has[1]:
            new = ("v-new", _compact(a, a_mask, unknown))
        if all(has) and old == SENSITIVE and new == SENSITIVE:
            self.add("sens", [indent, SENSITIVE], path)
            return State.UNKNOWABLE
        masked = _any(b_mask) or _any(a_mask) or _any(unknown)
        if all(has) and old[1] == new[1] and not masked:
            if self.all:
                self.add("ctx", [indent, ("v-ctx", new[1])])
            return State.SAME
        if all(has):
            values = [old, ("", " → "), new]
        else:
            values = [new if has[1] else old]
        self.add(_kind(has), [indent] + values, path)
        return State.CHANGED

    def _container(self, indent, b, a, has, change, path, depth) -> State:
        start = len(self.lines)
        is_map = _shape(a if has[1] else b) == "map"
        open_, close = ("{", "}") if is_map else ("[", "]")
        try:
            if is_map:
                counts = self.block(b, a, has, change, path, depth + 1)
            else:
                counts = self._list(b, a, has, change, path, depth + 1)
        except Exception:
            # a cut or failed change still names the containers it was in
            self.lines.insert(start, Line(_kind(has), [indent, ("", open_)]))
            raise
        found = max((s for s, n in counts.items() if n), default=State.NOTHING)
        if not all(has):
            if found == State.NOTHING:
                self.add(_kind(has), [indent, ("", open_ + close)], path)
                return State.CHANGED
            found = State.CHANGED
        elif found <= State.SAME and not self.all:
            del self.lines[start:]
            return found
        kind = {State.CHANGED: _kind(has), State.UNKNOWABLE: "sens"}.get(found, "ctx")
        head = Line(kind, [indent, ("", open_)])
        if path in self.replace_paths:
            head.segments.append(("force", "forces replacement"))
        self.lines.insert(start, head)
        hidden = counts[State.SAME]
        if hidden and not self.all:
            noun = "attribute" if is_map else "element"
            plural = "" if hidden == 1 else "s"
            pad = "    " * (depth + 1)
            self.add(
                "ctx", [("v-ctx", f"{pad}# {hidden} unchanged {noun}{plural} hidden")]
            )
        self.add("ctx" if all(has) else kind, [("", "    " * depth + close)])
        return found

    def _list(self, b, a, has, change, path, depth) -> Dict[State, int]:
        """
        Render a list's elements as a sequence diff, so sets and reordered or
        repeated elements show as removed and added. An element with anything
        masked never matches, since redaction hides what it holds.
        """
        b = b if has[0] and isinstance(b, list) else []
        a = a if has[1] and isinstance(a, list) else []
        b_mask = change.get("before_sensitive")
        a_masks = (change.get("after_sensitive"), change.get("after_unknown"))

        def keys(values, side, *masks):
            return [
                f"\0{side}{i}" if any(_any(_at(m, i)) for m in masks) else _key(v)
                for i, v in enumerate(values)
            ]

        counts = {state: 0 for state in State}
        for op, i1, i2, j1, j2 in _opcodes(
            keys(b, "b", b_mask), keys(a, "a", *a_masks)
        ):
            if op == "equal":
                counts[State.SAME] += i2 - i1
                for j in range(j1, j2) if self.all else ():
                    both = (True, True)
                    self.node("", a[j], a[j], both, {}, path + (j,), depth, True)
                continue
            if op == "replace" and i2 - i1 == j2 - j1:
                for i, j in zip(range(i1, i2), range(j1, j2)):
                    sub = {**_sub(change, j), "before_sensitive": _at(b_mask, i)}
                    both = (True, True)
                    counts[
                        self.node("", b[i], a[j], both, sub, path + (j,), depth, True)
                    ] += 1
                continue
            for i in range(i1, i2):
                sub = {"before_sensitive": _at(b_mask, i)}
                gone = (True, False)
                counts[self.node("", b[i], _ABSENT, gone, sub, _GONE, depth, True)] += 1
            for j in range(j1, j2):
                new = (False, True)
                sub = _sub(change, j)
                counts[
                    self.node("", _ABSENT, a[j], new, sub, path + (j,), depth, True)
                ] += 1
        return counts


def _opcodes(b: List[str], a: List[str]) -> List[Tuple[str, int, int, int, int]]:
    """
    SequenceMatcher's opcodes for two lists of keys, matching the common
    start and end first; a middle too big to match shows as replaced.
    """
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    ops = [("equal", 0, start, 0, start)] if start else []
    b_mid, a_mid = b[start : len(b) - end], a[start : len(a) - end]
    if len(b_mid) * len(a_mid) > MAX_MATCH:
        ops.append(("replace", start, len(b) - end, start, len(a) - end))
    elif b_mid or a_mid:
        matcher = SequenceMatcher(None, b_mid, a_mid, autojunk=False)
        ops += [
            (op, i1 + start, i2 + start, j1 + start, j2 + start)
            for op, i1, i2, j1, j2 in matcher.get_opcodes()
        ]
    if end:
        ops.append(("equal", len(b) - end, len(b), len(a) - end, len(a)))
    return ops
