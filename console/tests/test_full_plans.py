import gzip
import json

import botocore.exceptions
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_actions import GROUPS, NOW, PLAN_1, World, manifest
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report import layout
from tfworker.report.plan_json import encode

from tfworker_console import fullplans
from tfworker_console.app import create_app
from tfworker_console.fullplans import FullPlans, PlanAt
from tfworker_console.groups import Group, Groups, GroupsFile, Rule
from tfworker_console.settings import ConsoleSettings
from tfworker_console.stores import FullPlans as Limits
from tfworker_console.stores import StoreConfig, StoresFile

PLAN = {
    "resource_changes": [
        {
            "address": f"aws_thing.t{i}",
            "mode": "managed",
            "change": {"actions": ["create"], "before": None, "after": {"n": i}},
        }
        for i in range(3)
    ],
    "output_changes": {},
}
NOT_JSON = gzip.compress(b"not json")
REF = PlanAt("prod", "east", "network", PLAN_1)


def store(full_plans=True, **limits):
    stores = StoresFile.model_validate(
        {
            "stores": [
                {
                    "name": "prod",
                    "region": "us-east-1",
                    "bucket": "state",
                    "prefix": "tf/{deployment}",
                    "full_plans": full_plans,
                }
            ],
            "full_plans": limits,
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
        assert config.plan_json == Limits(
            max_size=5 * 1024**2, max_json_size=100 * 1024**2
        )
        assert StoreConfig(name="x", region="r", bucket="b").plan_json == Limits()
        assert StoresFile.model_validate({"full_plans": None}).full_plans == Limits()

    def test_limits(self):
        assert Limits(max_json_size="1GiB").max_json_size == 1024**3
        assert Limits(max_size="64MiB").max_size == 64 * 1024**2
        with pytest.raises(ValidationError):
            Limits(max_size="65MiB")
        with pytest.raises(ValidationError):
            Limits(max_json_size="1025MiB")
        with pytest.raises(ValidationError, match="must be at least max_size"):
            Limits(max_size="5MiB", max_json_size="1MiB")

    @pytest.mark.parametrize(
        "value, size",
        [(100, 100), ("100", 100), ("2KiB", 2048), ("5 MiB", 5 * 1024**2), ("7B", 7)],
    )
    def test_sizes(self, value, size):
        assert Limits(max_size=value).max_size == size

    @pytest.mark.parametrize("value", ["0", "5MB", "-1", "big", 0, "٥KiB"])
    def test_bad_sizes(self, value):
        with pytest.raises(ValidationError):
            Limits(max_size=value)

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
        reader = FullPlans({"prod": store(store_choice)}, groups(group))
        source = "group Prod" if group is not None else "store prod"
        assert reader.setting("prod", "alpha") == (shown, source)

    def test_unassigned_uses_the_store(self):
        assert groups(False).full_plans(store(True), "other") is True
        assert FullPlans({}, groups(None)).setting("gone", "alpha") == (False, None)


@pytest.fixture
def world(aws, sessions):  # noqa: F811
    return World(sessions)


def json_key(plan_id=PLAN_1):
    return f"tf/east/_tfworker/{layout.plan_json('network', plan_id)}"


def keep(world, body=None, plan_id=PLAN_1):
    world.s3.put_object(
        Bucket="state",
        Key=json_key(plan_id),
        Body=encode(PLAN) if body is None else body,
    )


def reader(full_plans=True, **limits):
    return FullPlans({"prod": store(full_plans, **limits)}, GROUPS)


class TestReader:
    def test_reads_and_renders(self, world):
        keep(world)
        view = reader().view(REF)
        assert (view.on, view.source, view.state) == (True, "store prod", "ok")
        assert [c.address for c in view.plan.resources] == [
            f"aws_thing.t{i}" for i in range(3)
        ]
        assert view.written_at is not None and view.more == 0

    def test_long_plans_are_cut(self, world, monkeypatch):
        monkeypatch.setattr(fullplans, "MAX_CHANGES", 2)
        keep(world)
        view = reader().view(REF)
        assert (len(view.plan.resources), view.more) == (2, 1)

    def test_without_render_only_checks(self, world):
        keep(world)
        view = reader().view(REF, render=False)
        assert (view.state, view.plan) == ("ok", None)

    def test_off(self, world):
        keep(world)
        assert reader(False).body(REF) == ("off", None, None)

    @pytest.mark.parametrize("plan_id", [PLAN_1, "not-a-ulid"])
    def test_missing(self, world, plan_id):
        ref = PlanAt("prod", "east", "network", plan_id)
        assert reader().view(ref).state == "missing"

    def test_too_large(self, world):
        keep(world)
        assert reader(max_size=10).body(REF)[0] == "too_large"
        assert reader(max_size=10).body(REF, read=False)[0] == "too_large"
        big = encode({"resource_changes": [], "pad": "x" * 5000})
        keep(world, big)
        limits = dict(max_size=len(big), max_json_size=len(big))
        assert reader(**limits).view(REF).state == "too_large"

    @pytest.mark.parametrize(
        "body",
        [
            b"not gzip",
            NOT_JSON,
            encode(PLAN)[:-12],
            encode(PLAN) + b"trailing",
        ],
    )
    def test_unreadable_bodies(self, world, body):
        keep(world, body)
        assert reader().view(REF).state == "unreadable"
        if body != NOT_JSON:
            assert reader().download(REF, gzipped=True) == ("unreadable", None)

    def test_every_gzip_member_counts(self, world, monkeypatch):
        monkeypatch.setattr(fullplans, "CHUNK", 7)
        body = gzip.compress(b"[1,") + gzip.compress(b"2]")
        assert fullplans.inflate(body, 5) == b"[1,2]"
        with pytest.raises(fullplans.TooLarge):
            fullplans.inflate(body, 4)
        assert fullplans.inflate(body, 5, keep=False) == b""
        keep(world, gzip.compress(b"{}") + gzip.compress(b"x" * 2000))
        assert reader(max_size=1000, max_json_size=1000).download(REF, True) == (
            "too_large",
            None,
        )

    def test_download(self, world):
        keep(world)
        assert reader().download(REF, gzipped=True) == ("ok", encode(PLAN))
        state, body = reader().download(REF, gzipped=False)
        assert (state, json.loads(body)) == ("ok", PLAN)
        assert reader(False).download(REF, gzipped=True) == ("off", None)

    @pytest.mark.parametrize(
        "error",
        [
            botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "GetObject"),
            botocore.exceptions.EndpointConnectionError(endpoint_url="x"),
        ],
    )
    def test_store_errors(self, world, error):
        class Broken:
            def get_object(self, **kwargs):
                raise error

        plans = FullPlans({"prod": store()}, GROUPS, client_for=lambda s: Broken())
        assert plans.view(REF).state == "unreadable"

    def test_a_body_that_fails_to_read(self, world):
        class Body:
            def read(self):
                raise OSError("reset")

        class Client:
            def get_object(self, **kwargs):
                return {"ContentLength": 1, "Body": Body()}

        plans = FullPlans({"prod": store()}, GROUPS, client_for=lambda s: Client())
        assert plans.body(REF) == ("unreadable", None, None)


@pytest.fixture
def client(world, engine, tmp_path):  # noqa: F811
    stores = tmp_path / "stores.yaml"
    stores.write_text(
        "stores:\n  - name: prod\n    region: us-east-1\n    bucket: state\n"
        "    prefix: tf/{deployment}\n    full_plans: true\n"
        "full_plans:\n  max_size: 1MiB\n  max_json_size: 1MiB\n"
    )
    app = create_app(
        ConsoleSettings(
            database_url=engine.url.render_as_string(hide_password=False),
            stores_file=str(stores),
            reconcile_interval=0,
        )
    )
    app.state.sessions = world.sessions
    app.state.clock = lambda: NOW
    return TestClient(app)


class TestApi:
    URL = f"/api/v1/plans/prod/{PLAN_1}/json"

    def test_downloads_the_json(self, world, client):
        world.add_plan(manifest())
        world.reconcile()
        keep(world)
        response = client.get(self.URL, headers={"Accept-Encoding": "identity"})
        assert response.status_code == 200
        assert response.json() == PLAN
        assert response.headers["content-disposition"] == (
            f'attachment; filename="{PLAN_1}.json"'
        )
        assert response.headers["cache-control"] == "private, no-store"

    def test_gzip_passes_through(self, world, client):
        world.add_plan(manifest())
        world.reconcile()
        keep(world)
        with client.stream(
            "GET", self.URL, headers={"Accept-Encoding": "gzip, br"}
        ) as response:
            assert response.headers["content-encoding"] == "gzip"
            assert b"".join(response.iter_raw()) == encode(PLAN)
        refused = client.get(self.URL, headers={"Accept-Encoding": "gzip;q=0"})
        assert "content-encoding" not in refused.headers
        assert refused.json() == PLAN

    @pytest.mark.parametrize(
        "header, accepted",
        [
            ("gzip", True),
            ("br, GZIP ; q=0.5", True),
            ("gzip;q=0", False),
            ("gzip;q=x", False),
            ("x-gzip", False),
            ("", False),
        ],
    )
    def test_accept_encoding(self, header, accepted):
        from tfworker_console.api import _accepts_gzip

        assert _accepts_gzip(header) is accepted

    @pytest.mark.parametrize("encoding", ["gzip", "identity"])
    def test_bad_bodies_are_refused_either_way(self, world, client, encoding):
        world.add_plan(manifest())
        world.reconcile()
        headers = {"Accept-Encoding": encoding}
        keep(world, b"not gzip")
        assert client.get(self.URL, headers=headers).status_code == 502
        keep(world, gzip.compress(b"x" * (1024**2 + 1)))
        assert client.get(self.URL, headers=headers).status_code == 413

    def test_a_group_turning_it_off_reads_nothing(self, world, client):
        from tfworker_console.groups import Group, Groups, GroupsFile, Rule

        world.add_plan(manifest())
        world.reconcile()
        keep(world)
        plans = client.app.state.full_plans
        plans.groups = Groups(
            GroupsFile(
                groups=[Group(name="Production", full_plans=False)],
                rules=[Rule(match="*", group="Production")],
            )
        )
        plans._client_for = lambda s: pytest.fail("read the store")
        assert client.get(self.URL).status_code == 404

    def test_a_viewer_of_another_group_gets_nothing(self, world, client):
        from tfworker_console.auth import Grant, Principal
        from tfworker_console.security import require_viewer

        world.add_plan(manifest())
        world.reconcile()
        keep(world)
        scoped = Principal("v", "user", [Grant("viewer", frozenset({"Sandbox"}))])
        client.app.dependency_overrides[require_viewer] = lambda: scoped
        assert client.get(self.URL).status_code == 404

    def test_errors(self, world, client):
        assert client.get(self.URL).status_code == 404
        world.add_plan(manifest())
        world.reconcile()
        assert "no full plan" in client.get(self.URL).json()["detail"]
        keep(world, b"x" * (1024**2 + 1))
        assert client.get(self.URL).status_code == 413

    def test_store_errors(self, world, client):
        world.add_plan(manifest())
        world.reconcile()

        class Broken:
            def get_object(self, **kwargs):
                raise botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "x")

        client.app.state.full_plans._client_for = lambda s: Broken()
        assert client.get(self.URL).status_code == 502
