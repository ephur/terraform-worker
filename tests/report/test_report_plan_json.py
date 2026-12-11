from tfworker.report.plan_json import decode, encode, plan_json_key, redact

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
    assert change["after"] == [1, 2]


def test_missing_sections():
    assert redact({}) == {"resource_changes": [], "output_changes": {}}
    assert redact({"resource_changes": [{"address": "a", "change": "x"}]})[
        "resource_changes"
    ] == [{"address": "a", "change": {}}]


def test_round_trip_and_key():
    plan = redact(PLAN)
    assert decode(encode(plan)) == plan
    assert encode(plan) == encode(plan)
    assert (
        plan_json_key("tf/prod", "net", "01ABC")
        == "tf/prod/_tfworker/plan-json/net/01ABC.json.gz"
    )
