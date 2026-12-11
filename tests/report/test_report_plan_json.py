import pytest

from tfworker.report.plan_json import decode, encode, redact

PLAN = {
    "format_version": "1.2",
    "terraform_version": "1.14.0",
    "variables": {"password": {"value": "hunter2"}},
    "prior_state": {"values": {}},
    "configuration": {},
    "resource_changes": [
        {
            "address": "aws_db_instance.main",
            "type": "aws_db_instance",
            "change": {
                "actions": ["update"],
                "before": {
                    "password": "old",
                    "tags": {"Owner": "a", "Token": "t1"},
                    "rules": [{"cidr": "10.0.0.0/8", "key": "k1"}],
                    "port": 5432,
                },
                "after": {
                    "password": "new",
                    "tags": {"Owner": "b", "Token": "t2"},
                    "rules": [{"cidr": "10.0.0.0/16", "key": "k2"}],
                    "port": 5432,
                },
                "after_unknown": {"arn": True},
                "before_sensitive": {
                    "password": True,
                    "tags": {"Token": True},
                    "rules": [{"key": True}],
                },
                "after_sensitive": {
                    "password": True,
                    "tags": {"Token": True},
                    "rules": [{"key": True}],
                },
                "replace_paths": [["port"]],
            },
        },
        {
            "address": "aws_s3_bucket.imported",
            "change": {
                "actions": ["no-op"],
                "before": None,
                "after": {"bucket": "b"},
                "importing": {"id": "b"},
                "generated_config": 'resource "x" { secret = "s" }',
            },
        },
        "not a resource change",
    ],
    "output_changes": {
        "endpoint": {"actions": ["update"], "before": "a", "after": "b"},
        "token": {
            "actions": ["create"],
            "before": None,
            "after": "secret",
            "before_sensitive": False,
            "after_sensitive": True,
        },
        "broken": None,
    },
}


def test_keeps_only_the_changes():
    kept = redact(PLAN)
    assert set(kept) == {
        "format_version",
        "terraform_version",
        "resource_changes",
        "output_changes",
    }
    assert [rc["address"] for rc in kept["resource_changes"]] == [
        "aws_db_instance.main",
        "aws_s3_bucket.imported",
    ]


def test_sensitive_values_are_nulled_and_masks_kept():
    change = redact(PLAN)["resource_changes"][0]["change"]
    assert change["before"] == {
        "password": None,
        "tags": {"Owner": "a", "Token": None},
        "rules": [{"cidr": "10.0.0.0/8", "key": None}],
        "port": 5432,
    }
    assert change["after"]["password"] is None
    assert change["after"]["tags"] == {"Owner": "b", "Token": None}
    assert change["after_sensitive"]["password"] is True
    assert change["after_unknown"] == {"arn": True}
    assert change["replace_paths"] == [["port"]]


def test_generated_config_is_dropped():
    change = redact(PLAN)["resource_changes"][1]["change"]
    assert "generated_config" not in change
    assert change["importing"] == {"id": "b"}


def test_sensitive_outputs():
    outputs = redact(PLAN)["output_changes"]
    assert outputs["token"]["after"] is None
    assert outputs["endpoint"] == {"actions": ["update"], "before": "a", "after": "b"}
    assert "broken" not in outputs


def test_nothing_in_the_input_is_changed():
    redact(PLAN)
    assert PLAN["resource_changes"][0]["change"]["before"]["password"] == "old"


def test_a_mask_of_another_shape_hides_the_value():
    plan = {
        "resource_changes": [
            {
                "change": {
                    "before": "flat",
                    "before_sensitive": {"nested": True},
                    "after": [1, 2],
                    "after_sensitive": [],
                }
            }
        ]
    }
    change = redact(plan)["resource_changes"][0]["change"]
    assert change["before"] is None
    assert change["after"] is None


def test_missing_sections():
    assert redact({}) == {"resource_changes": [], "output_changes": {}}
    assert redact({"resource_changes": [{"address": "a", "change": "x"}]})[
        "resource_changes"
    ] == [{"address": "a", "change": {}}]


def test_round_trip():
    plan = redact(PLAN)
    assert decode(encode(plan)) == plan
    assert encode(plan) == encode(plan)


def scrub(value, mask):
    plan = {
        "resource_changes": [
            {"change": {"after": value, "after_sensitive": mask, "before": None}}
        ]
    }
    return redact(plan)["resource_changes"][0]["change"]["after"]


def test_true_over_a_container_hides_all_of_it():
    assert scrub({"tags": {"a": "1"}}, {"tags": True}) == {"tags": None}
    assert scrub({"rules": [{"k": "s"}]}, {"rules": True}) == {"rules": None}


def test_list_masks_with_false_entries():
    assert scrub(["a", "b"], [False, True]) == ["a", None]
    assert scrub([{"k": "a"}, {"k": "b"}], [{}, {"k": True}]) == [
        {"k": "a"},
        {"k": None},
    ]


def test_list_elements_beyond_the_mask_are_hidden():
    assert scrub(["a", "b"], [False]) == ["a", None]
    # a set with unknown elements is shorter than its mask
    assert scrub(["a"], [False, True]) == ["a"]


def test_deep_nesting():
    value = {"block": [{"map": {"inner": ["x", "y"]}, "other": 1}]}
    mask = {"block": [{"map": {"inner": [False, True]}}]}
    assert scrub(value, mask) == {
        "block": [{"map": {"inner": ["x", None]}, "other": 1}]
    }


def test_a_mark_on_either_side_hides_both():
    change = redact(
        {
            "resource_changes": [
                {
                    "change": {
                        "before": {"v": "s3cret", "w": 1},
                        "after": {"v": "s3cret", "w": 2},
                        "before_sensitive": {},
                        "after_sensitive": {"v": True},
                    }
                }
            ],
            "output_changes": {
                "o": {
                    "before": "x",
                    "after": "x",
                    "before_sensitive": True,
                    "after_sensitive": False,
                }
            },
        }
    )
    rc = change["resource_changes"][0]["change"]
    assert (rc["before"], rc["after"]) == ({"v": None, "w": 1}, {"v": None, "w": 2})
    assert rc["before_sensitive"] == rc["after_sensitive"] == {"v": True}
    o = change["output_changes"]["o"]
    assert (o["before"], o["after"]) == (None, None)
    assert o["before_sensitive"] is o["after_sensitive"] is True


@pytest.mark.parametrize(
    "a, b, union",
    [
        ({"x": True}, {"y": [False, True]}, {"x": True, "y": [False, True]}),
        ([True], [False, {"z": True}], [True, {"z": True}]),
        ([{"z": True}, False], [False], [{"z": True}, False]),
        ({"x": True}, [True], True),
        (None, {"x": True}, {"x": True}),
        ({"x": True}, False, {"x": True}),
    ],
)
def test_masks_union(a, b, union):
    from tfworker.report.plan_json import _union

    assert _union(a, b) == union


@pytest.mark.parametrize(
    "importing, kept",
    [
        ({"id": "b", "identity": {"account": "123"}, "later": 1}, {"id": "b"}),
        ({"identity": {"account": "123"}}, {}),
        ("b", {}),
    ],
)
def test_only_the_import_id_is_kept(importing, kept):
    plan = {"resource_changes": [{"change": {"importing": importing}}]}
    assert redact(plan)["resource_changes"][0]["change"]["importing"] == kept


def test_unknown_keys_are_left_out():
    rc = redact(
        {
            "resource_changes": [
                {
                    "address": "a",
                    "future_field": "secret",
                    "change": {"actions": ["create"], "future": "secret"},
                }
            ]
        }
    )["resource_changes"][0]
    assert rc == {"address": "a", "change": {"actions": ["create"]}}


def test_bad_shapes():
    for plan in ([], None, "x", 5):
        with pytest.raises(ValueError):
            redact(plan)
    assert redact({"resource_changes": 5, "output_changes": []}) == {
        "resource_changes": [],
        "output_changes": {},
    }
