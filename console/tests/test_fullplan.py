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
    assert change.why == "delete, create · 3 attributes · because `ami` forces it"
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
    change = one(
        resource(
            ["update"],
            before={"v": {"a": 1, "pw": None}},
            after={"v": "s"},
            before_sensitive={"v": {"pw": True}},
            replace_paths=[["v"]],
        )
    )
    assert text(change) == [
        "del v = {",
        "del     a  = 1",
        "del     pw = (sensitive value)",
        "del }",
        'add v = "s"[forces replacement]',
    ]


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
        "sens l = [",
        "sens     (sensitive value)",
        "ctx     # 1 unchanged element hidden",
        "ctx ]",
    ]
    assert change.why == "update · 0 attributes"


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
    assert whys["i"] == "import i"
    assert build({}).resources == [] and build({}).outputs == []


def test_long_changes_are_cut(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_LINES", 3)
    change = one(resource(["create"], after={f"k{i}": i for i in range(5)}))
    assert len(change.lines) == 3
    assert change.cut is True


def test_a_cut_change_names_the_containers_it_was_in(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_LINES", 4)
    change = one(
        resource(["create"], after={"a": 1, "m": {"l": list(range(10))}, "z": 1})
    )
    assert change.cut is True
    assert text(change) == [
        "add a = 1",
        "add m = {",
        "add     l = [",
        "add         0",
        "add         1",
        "add         2",
    ]


def test_nulls_in_lists_are_shown():
    assert text(one(resource(["create"], after={"l": [None, 1]}))) == [
        "add l = [",
        "add     null",
        "add     1",
        "add ]",
    ]
    assert lines_of({"l": [1, None, 3]}, {"l": [1, 2, 3]}) == [
        "chg l = [",
        "chg     null → 2",
        "ctx     # 2 unchanged elements hidden",
        "ctx ]",
    ]


def test_long_values_are_clipped(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_TEXT", 5)
    assert text(one(resource(["create"], after={"s": "abcdefgh"}))) == [
        'add s = "abcd… (5 more characters)'
    ]
    monkeypatch.setattr(fullplan, "MAX_DEPTH", 0)
    assert text(one(resource(["create"], after={"m": {"k": "abcdef"}}))) == [
        'add m = {"k":… (10 more characters)'
    ]


def test_a_mask_over_the_whole_resource():
    change = one(resource(["create"], after={"a": None}, after_sensitive=True))
    assert text(change) == ["add a = (sensitive value)"]


def lines_of(before, after, all_attributes=False, **masks):
    return text(one(resource(["update"], before, after, **masks), all_attributes))


@pytest.mark.parametrize(
    "before, after, expected",
    [
        (["a"], ["a", "a"], ['add     "a"', "ctx     # 1 unchanged element hidden"]),
        (
            ["a", "b"],
            ["b", "a", "a"],
            [
                'add     "b"',
                'chg     "b" → "a"',
                "ctx     # 1 unchanged element hidden",
            ],
        ),
        (
            ["a", "c", "e"],
            ["c", "e", "f"],
            ['del     "a"', 'add     "f"', "ctx     # 2 unchanged elements hidden"],
        ),
        ([1], [True], ["chg     1 → true"]),
    ],
)
def test_lists_diff_as_sequences(before, after, expected):
    assert lines_of({"l": before}, {"l": after})[1:-1] == expected


def test_numbers_and_booleans_differ():
    assert lines_of({"v": 1, "w": 0}, {"v": True, "w": False}) == [
        "chg v = 1 → true",
        "chg w = 0 → false",
    ]


def test_nested_false_masks_match():
    assert lines_of(
        {"l": [["a"], ["b"]]},
        {"l": [["a"], ["b"], ["c"]]},
        after_unknown={"l": [[False], [False], [False]]},
    ) == [
        "chg l = [",
        "add     [",
        'add         "c"',
        "add     ]",
        "ctx     # 2 unchanged elements hidden",
        "ctx ]",
    ]


def test_masked_elements_never_match():
    assert lines_of(
        {"l": [{"n": "x", "pw": None}]},
        {"l": [{"n": "x", "pw": None}, {"n": "y", "pw": None}]},
        before_sensitive={"l": [{"pw": True}]},
        after_sensitive={"l": [{"pw": True}, {"pw": True}]},
    ) == [
        "chg l = [",
        "del     {",
        'del         n  = "x"',
        "del         pw = (sensitive value)",
        "del     }",
        "add     {",
        'add         n  = "x"',
        "add         pw = (sensitive value)",
        "add     }",
        "add     {",
        'add         n  = "y"',
        "add         pw = (sensitive value)",
        "add     }",
        "ctx ]",
    ]


def test_null_to_a_container_keeps_its_masks():
    assert lines_of(
        {"m": None},
        {"m": {"a": 1, "pw": None}},
        after_unknown={"m": {"id": True}},
        after_sensitive={"m": {"pw": True}},
        replace_paths=[["m", "a"]],
    ) == [
        "add m = {",
        "add     a  = 1[forces replacement]",
        "add     id = (known after apply)",
        "add     pw = (sensitive value)",
        "add }",
    ]


def test_an_unknown_container_masks_its_old_value():
    assert lines_of(
        {"m": {"a": 1, "pw": None}},
        {},
        before_sensitive={"m": {"pw": True}},
        after_unknown={"m": True},
    ) == ['chg m = {"a": 1, "pw": (sensitive value)} → (known after apply)']


def test_sensitivity_on_one_side():
    assert lines_of(
        {"u": None, "v": "x"},
        {"u": "x", "v": None},
        before_sensitive={"u": True},
        after_sensitive={"v": True},
    ) == [
        'chg u = (sensitive value) → "x"',
        'chg v = "x" → (sensitive value)',
    ]


def test_a_nested_unknown_under_a_missing_key():
    assert text(
        one(resource(["create"], after={}, after_unknown={"m": {"x": True}}))
    ) == [
        "add m = {",
        "add     x = (known after apply)",
        "add }",
    ]


def test_all_attributes_with_a_longer_list():
    assert lines_of({"l": [1, 2]}, {"l": [1, 2, 3]}, all_attributes=True) == [
        "chg l = [",
        "ctx     1",
        "ctx     2",
        "add     3",
        "ctx ]",
    ]


def test_nulls_are_not_counted_as_unchanged():
    change = one(
        resource(["update"], {"a": 1, "n": None, "m": None}, {"a": 2, "n": None})
    )
    assert change.hidden == 0


def test_unchanged_masked_values_count_as_unchanged():
    change = one(
        resource(
            ["update"],
            {"m": {"a": 1}},
            {"m": {"a": 1}},
            after_unknown={"m": {"a": False}},
        )
    )
    assert change.hidden == 1


def test_deep_values_are_shown_on_one_line(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_DEPTH", 2)
    deep = {"a": {"b": {"c": 1}}}
    assert lines_of({"v": deep}, {"v": {"a": {"b": {"c": 2}}}}) == [
        "chg v = {",
        "chg     a = {",
        'chg         b = {"c": 1} → {"c": 2}',
        "ctx     }",
        "ctx }",
    ]
    assert lines_of({"v": deep}, {"v": deep}, all_attributes=True)[2] == (
        'ctx         b = {"c": 1}'
    )


def test_values_too_deep_to_compare_degrade():
    deep = after = 1
    for _ in range(2000):
        deep, after = [deep], [after]
    change = one(resource(["update"], {"v": deep}, {"v": [after, 2]}))
    assert text(change)[-1] == "ctx # could not be shown"


def test_a_value_that_cannot_be_rendered(monkeypatch):
    monkeypatch.setattr(
        fullplan, "_value", lambda value: (_ for _ in ()).throw(ValueError())
    )
    assert text(one(resource(["create"], after={"a": 1}))) == [
        "ctx # could not be shown"
    ]


@pytest.mark.parametrize(
    "actions, action, why",
    [
        (["forget"], "forget", "forget"),
        (["create", "forget"], "replace", "create, forget · 1 attribute"),
    ],
)
def test_forget(actions, action, why):
    change = one(resource(actions, before={"a": 1}, after={"a": 2}))
    assert (change.action, change.why) == (action, why)


def test_imports_and_moves_are_named():
    rc = resource(["update"], {"a": 1}, {"a": 2}, importing={"id": "i-1"})
    rc["previous_address"] = "aws_thing.old"
    assert one(rc).why == "update · 1 attribute · import i-1 · moved from aws_thing.old"
    assert one(resource(["no-op"], importing={"id": None})).why == "import"


@pytest.mark.parametrize(
    "plan",
    [
        None,
        [],
        {"resource_changes": {"a": 1}, "output_changes": []},
        {"resource_changes": [1, {"change": []}, {"change": {"actions": 5}}]},
        {
            "resource_changes": [
                {
                    "address": None,
                    "action_reason": [],
                    "change": {"actions": [1, "create"], "after": {}},
                }
            ]
        },
        {"output_changes": {"x": None, "y": {"actions": "update"}}},
    ],
)
def test_malformed_plans(plan):
    result = build(plan)
    assert [c.address for c in result.resources] in ([], ["?"])
    assert result.outputs == []


def test_bad_replace_paths_are_ignored():
    rc = resource(
        ["update"], {"a": 1}, {"a": 2}, replace_paths=[[["x"]], "a", [{"k": 1}]]
    )
    assert text(one(rc)) == ["chg a = 1 → 2"]


def test_big_lists_and_maps_are_quick():
    import time

    started = time.monotonic()
    one(
        resource(["update"], {"l": list(range(20000))}, {"l": list(range(20000)) + [1]})
    )
    one(resource(["update"], {"l": ["a"] * 20000}, {"l": ["a"] * 20000 + ["b"]}))
    one(resource(["update"], {"l": ["a", "b"] * 3000}, {"l": ["b", "a"] * 3000}))
    one(
        resource(
            ["update"],
            {f"k{i}": i for i in range(20000)},
            {f"k{i}": i + 1 for i in range(20000)},
        )
    )
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    "before, after, expected",
    [
        (
            list("abc"),
            list("abXc"),
            [("equal", 0, 2, 0, 2), ("insert", 2, 2, 2, 3), ("equal", 2, 3, 3, 4)],
        ),
        (list("ab"), list("ab"), [("equal", 0, 2, 0, 2)]),
        (
            list("xaay"),
            list("xbby"),
            [("equal", 0, 1, 0, 1), ("replace", 1, 3, 1, 3), ("equal", 3, 4, 3, 4)],
        ),
    ],
)
def test_opcodes(before, after, expected, monkeypatch):
    assert fullplan._opcodes(before, after) == expected
    monkeypatch.setattr(fullplan, "MAX_MATCH", 0)
    assert fullplan._opcodes(list("xaby"), list("xbay")) == [
        ("equal", 0, 1, 0, 1),
        ("replace", 1, 3, 1, 3),
        ("equal", 3, 4, 3, 4),
    ]


def test_odd_replace_paths_and_importing():
    rc = resource(["update"], {"a": 1}, {"a": 2}, replace_paths=5, importing=True)
    change = one(rc)
    assert (change.action, text(change)) == ("update", ["chg a = 1 → 2"])


def test_a_forced_container_and_a_deep_unknown(monkeypatch):
    monkeypatch.setattr(fullplan, "MAX_DEPTH", 1)
    assert lines_of(
        {"t": {"a": {"x": 1}}},
        {"t": {"a": {"x": 2}}},
        after_unknown={"t": {"a": {"y": True}}},
        replace_paths=[["t"]],
    ) == [
        "chg t = {[forces replacement]",
        'chg     a = {"x": 1} → {"x": 2, "y": (known after apply)}',
        "ctx }",
    ]


def test_build_stops_at_a_limit():
    def rc(address, actions):
        return {"address": address, "change": {"actions": actions}}

    plan = {
        "resource_changes": [
            rc("a.create", ["create"]),
            rc("b.delete", ["delete"]),
            rc("c.update", ["update"]),
        ]
    }
    built = fullplan.build(plan, limit=2)
    assert [c.address for c in built.resources] == ["b.delete", "c.update"]
    assert built.more == 1
    assert fullplan.build(plan).more == 0
