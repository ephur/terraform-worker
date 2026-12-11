import pytest

from tfworker_console import fullplan
from tfworker_console.fullplan import action_of, build


def text(change):
    return [
        f"{line.kind} "
        + "".join(f"[{t}]" if c == "force" else t for c, t in line.segments)
        for line in change.lines
    ]


def resource(actions, before=None, after=None, **masks):
    return {
        "address": "aws_thing.x",
        "mode": "managed",
        "change": {"actions": actions, "before": before, "after": after, **masks},
    }


def one(rc, all_attributes=False):
    plan = build({"resource_changes": [rc]}, all_attributes)
    assert len(plan.resources) == 1
    return plan.resources[0]


@pytest.mark.parametrize(
    "actions, importing, action",
    [
        (["create", "delete"], False, "replace"),
        (["delete", "create"], False, "replace"),
        (["create"], False, "create"),
        (["delete"], False, "delete"),
        (["update"], False, "update"),
        (["read"], False, "read"),
        (["no-op"], True, "import"),
        (["no-op"], False, None),
        ([], False, None),
    ],
)
def test_action_of(actions, importing, action):
    assert action_of(actions, importing) == action


def test_replace_with_forced_unknown_and_sensitive():
    change = one(
        resource(
            ["delete", "create"],
            before={"ami": "a1", "id": "i-1", "pw": None, "tags": {"A": "1", "B": "2"}},
            after={"ami": "a2", "pw": None, "tags": {"A": "3", "B": "2"}},
            after_unknown={"id": True},
            before_sensitive={"pw": True},
            after_sensitive={"pw": True},
            replace_paths=[["ami"], "bad"],
        )
    )
    assert change.action == "replace"
    assert change.why == "delete, create · 4 attributes · because `ami` forces it"
    assert text(change) == [
        'chg ami  = "a1" → "a2"[forces replacement]',
        'chg id   = "i-1" → (known after apply)',
        "sens pw   = (sensitive value)",
        "chg tags = {",
        'chg     A = "1" → "3"',
        "ctx     # 1 unchanged attribute hidden",
        "ctx }",
    ]
    assert change.hidden == 0


def test_all_attributes_shows_unchanged_values():
    rc = resource(
        ["update"],
        before={"a": 1, "b": "x", "m": {"k": "v"}},
        after={"a": 2, "b": "x", "m": {"k": "v"}},
    )
    assert one(rc).hidden == 2
    assert one(rc).why == "update · 1 attribute"
    assert text(one(rc, all_attributes=True)) == [
        "chg a = 1 → 2",
        'ctx b = "x"',
        "ctx m = {",
        'ctx     k = "v"',
        "ctx }",
    ]


def test_create_leaves_out_nulls_and_shows_unknowns():
    change = one(
        resource(
            ["create"],
            after={"name": "n", "tags": None, "list": [], "map": {}, "secret": None},
            after_unknown={"arn": True},
            after_sensitive={"secret": True},
        )
    )
    assert change.why == "create"
    assert text(change) == [
        "add arn    = (known after apply)",
        "add list   = []",
        "add map    = {}",
        'add name   = "n"',
        "add secret = (sensitive value)",
    ]


def test_delete():
    change = one(
        resource(["delete"], before={"n": "x", "s": None}, before_sensitive={"s": True})
    )
    assert text(change) == ['del n = "x"', "del s = (sensitive value)"]


def test_lists_of_the_same_length_compare_by_index():
    change = one(
        resource(
            ["update"],
            before={"l": ["a", "b", "c"]},
            after={"l": ["a", "x", "c"]},
            after_unknown={"l": [False, False, False]},
        )
    )
    assert text(change) == [
        "chg l = [",
        'chg     "b" → "x"',
        "ctx     # 2 unchanged elements hidden",
        "ctx ]",
    ]


def test_lists_that_change_length_show_removed_and_added_elements():
    change = one(
        resource(
            ["update"],
            before={"l": [{"p": 1}, {"p": 2}]},
            after={"l": [{"p": 2}, {"p": 3}, {"p": 4}]},
            after_unknown={"l": [{}, {}, {"p": True}]},
        )
    )
    assert text(change) == [
        "chg l = [",
        "del     {",
        "del         p = 1",
        "del     }",
        "add     {",
        "add         p = 3",
        "add     }",
        "add     {",
        "add         p = (known after apply)",
        "add     }",
        "ctx     # 1 unchanged element hidden",
        "ctx ]",
    ]


def test_a_value_that_changes_type():
    change = one(resource(["update"], before={"v": {"a": 1}}, after={"v": "s"}))
    assert text(change) == ['chg v = {"a": 1} → "s"']


def test_unchanged_sensitive_list_elements():
    change = one(
        resource(
            ["update"],
            before={"l": [None, "b"]},
            after={"l": [None, "b"]},
            before_sensitive={"l": [True]},
            after_sensitive={"l": [True]},
        )
    )
    assert text(change) == [
        "chg l = [",
        "sens     (sensitive value)",
        "ctx     # 1 unchanged element hidden",
        "ctx ]",
    ]


def test_outputs():
    plan = build(
        {
            "output_changes": {
                "ip": {
                    "actions": ["update"],
                    "before": "1",
                    "after": None,
                    "after_unknown": True,
                },
                "new": {"actions": ["create"], "before": None, "after": {"a": [1]}},
                "old": {"actions": ["delete"], "before": "x", "after": None},
                "pw": {
                    "actions": ["update"],
                    "before_sensitive": True,
                    "after_sensitive": True,
                },
                "same": {"actions": ["no-op"], "before": 1, "after": 1},
            }
        }
    )
    assert [(c.address, c.action, text(c)) for c in plan.outputs] == [
        ("output.ip", "update", ['chg = "1" → (known after apply)']),
        (
            "output.new",
            "create",
            ["add = {", "add     a = [", "add         1", "add     ]", "add }"],
        ),
        ("output.old", "delete", ['del = "x"']),
        ("output.pw", "update", ["sens = (sensitive value)"]),
    ]


def test_groups_reasons_and_skipped_changes():
    plan = build(
        {
            "resource_changes": [
                {**resource(["create"], after={"a": 1}), "address": "c"},
                {**resource(["update"], {"a": 1}, {"a": 2}), "address": "u"},
                {**resource(["no-op"]), "address": "n"},
                {**resource(["create"]), "address": "d", "mode": "data"},
                {
                    **resource(["read"]),
                    "address": "r",
                    "mode": "data",
                    "action_reason": "read_because_dependency_pending",
                },
                {
                    **resource(["delete"], before={"a": 1}),
                    "address": "x",
                    "action_reason": "something_new",
                },
                {
                    "address": "i",
                    "change": {"actions": ["no-op"], "importing": {"id": "i"}},
                },
                {"mode": "managed"},
            ]
        }
    )
    assert [(a, [c.address for c in cs]) for a, cs in plan.groups()] == [
        ("delete", ["x"]),
        ("update", ["u"]),
        ("create", ["c"]),
        ("import", ["i"]),
        ("read", ["r"]),
    ]
    whys = {c.address: c.why for c in plan.resources}
    assert whys["r"] == "read · a dependency has changes"
    assert whys["x"] == "delete · something_new"
    assert whys["i"] == "import"
    assert build({}).resources == [] and build({}).outputs == []


def test_long_changes_are_cut(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_LINES", 3)
    change = one(resource(["create"], after={f"k{i}": i for i in range(5)}))
    assert len(change.lines) == 3
    assert change.cut == 2


def test_a_mask_over_the_whole_resource():
    change = one(resource(["create"], after={"a": None}, after_sensitive=True))
    assert text(change) == ["add a = (sensitive value)"]
