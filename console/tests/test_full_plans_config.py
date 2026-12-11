import pytest
from pydantic import ValidationError
from sqlalchemy import select
from test_reconcile import engine, sessions  # noqa: F401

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
        assert FullPlans(max_size="16MiB").max_size == 16 * 1024**2
        with pytest.raises(ValidationError):
            FullPlans(max_size="17MiB")
        with pytest.raises(ValidationError):
            FullPlans(max_json_size="1025MiB")
        with pytest.raises(ValidationError, match="must be at least max_size"):
            FullPlans(max_size="5MiB", max_json_size="1MiB")
        with pytest.raises(ValidationError):
            FullPlans(fetch_limit=0)

    def test_an_empty_block_has_the_defaults(self):
        stores = StoresFile.model_validate({"full_plans": None})
        assert stores.full_plans == FullPlans()

    @pytest.mark.parametrize(
        "value, size",
        [
            (100, 100),
            ("100", 100),
            ("2KiB", 2048),
            ("5 MiB", 5 * 1024**2),
            ("16MiB", 16 * 1024**2),
            ("7B", 7),
        ],
    )
    def test_sizes(self, value, size):
        assert FullPlans(max_size=value).max_size == size

    @pytest.mark.parametrize("value", ["0", "5MB", "-1", "big", 0, "\u0665KiB"])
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


def test_plan_json_round_trips_and_survives_a_rebuild(sessions):  # noqa: F811
    from datetime import datetime, timezone

    from sqlalchemy.orm import undefer

    from tfworker_console import db
    from tfworker_console.reconcile import Reconciler

    assert "plan_json" not in db.PROJECTION
    body = bytes(range(256)) * 512
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with sessions() as session:
        for plan_id, kept in (("P1", body), ("P2", None)):
            session.add(
                db.PlanJson(
                    store="prod",
                    plan_id=plan_id,
                    deployment="alpha",
                    definition="net",
                    written_at=at,
                    size=len(body),
                    body=kept,
                )
            )
        session.commit()
    Reconciler([], sessions).rebuild()
    with sessions() as session:
        row = session.get(db.PlanJson, ("prod", "P1"))
        assert "body" not in row.__dict__
        assert row.body == body
        assert row.written_at == at
        rows = session.scalars(
            select(db.PlanJson)
            .options(undefer(db.PlanJson.body))
            .order_by(db.PlanJson.plan_id)
        ).all()
        assert [(r.plan_id, r.body) for r in rows] == [("P1", body), ("P2", None)]
