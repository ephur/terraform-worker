import pytest
from pydantic import ValidationError

from tfworker_console.groups import Group, Groups, GroupsFile, Rule
from tfworker_console.stores import FullPlans, StoreConfig, StoresFile


def store(full_plans=True, **options):
    stores = StoresFile.model_validate(
        {
            "stores": [
                {
                    "name": "prod",
                    "region": "us-east-1",
                    "bucket": "prod-state",
                    "full_plans": full_plans,
                }
            ],
            "full_plans": options,
        }
    )
    return stores.stores[0]


def groups(full_plans):
    return Groups(
        GroupsFile(
            groups=[Group(name="Prod", full_plans=full_plans)],
            rules=[Rule(match="alpha", group="Prod")],
        )
    )


class TestConfig:
    def test_defaults(self):
        config = store(full_plans=False)
        assert config.full_plans is False
        assert config.plan_json == FullPlans(
            max_size=5 * 1024**2, max_json_size=100 * 1024**2, fetch_limit=500
        )
        assert config.plan_json.keep is None

    def test_limits(self):
        assert FullPlans(max_json_size="1GiB").max_json_size == 1024**3
        assert FullPlans(max_size="64MiB").max_size == 64 * 1024**2
        with pytest.raises(ValidationError):
            FullPlans(max_size="65MiB")
        with pytest.raises(ValidationError):
            FullPlans(fetch_limit=0)

    @pytest.mark.parametrize(
        "value, size",
        [
            (100, 100),
            ("100", 100),
            ("2KiB", 2048),
            ("5 MiB", 5 * 1024**2),
            ("64MiB", 64 * 1024**2),
            ("7B", 7),
        ],
    )
    def test_sizes(self, value, size):
        assert FullPlans(max_size=value).max_size == size

    @pytest.mark.parametrize("value", ["0", "5MB", "-1", "big", 0])
    def test_bad_sizes(self, value):
        with pytest.raises(ValidationError):
            FullPlans(max_size=value)

    def test_keep(self):
        assert FullPlans(keep="2d").keep == 2 * 86400
        assert FullPlans(keep=None).keep is None
        with pytest.raises(ValidationError, match="keep must be longer than zero"):
            FullPlans(keep=0)

    def test_a_store_alone_has_the_defaults(self):
        config = StoreConfig(name="x", region="us-east-1", bucket="b")
        assert config.plan_json.max_size == 5 * 1024**2

    @pytest.mark.parametrize(
        "group, store_choice, shown",
        [
            (None, True, True),
            (None, False, False),
            (False, True, False),
            (True, False, True),
        ],
    )
    def test_the_group_wins_when_set(self, group, store_choice, shown):
        assert groups(group).full_plans(store(store_choice), "alpha") is shown

    def test_unassigned_uses_the_store(self):
        assert groups(False).full_plans(store(True), "other") is True
