import gzip
import json
from datetime import datetime, timezone

import pytest
from test_api import client, engine, sessions  # noqa: F401
from test_full_plans_config import store
from tfworker.report.plan_json import encode

from tfworker_console import db
from tfworker_console.groups import Group, Groups, GroupsFile, Rule

PAGE = "/plans/prod/P1"
WRITTEN = datetime(2026, 12, 10, 14, 3, tzinfo=timezone.utc)
PLAN = {
    "resource_changes": [
        {
            "address": "aws_instance.web",
            "mode": "managed",
            "change": {
                "actions": ["delete", "create"],
                "before": {"ami": "ami-1", "name": "web"},
                "after": {"ami": "<script>x</script>", "name": "web"},
                "replace_paths": [["ami"]],
            },
        }
    ],
    "output_changes": {
        "ip": {"actions": ["update"], "before": "10.0.0.1", "after_unknown": True}
    },
}


def keep(sessions, body):  # noqa: F811
    with sessions() as session:
        session.add(
            db.PlanJson(
                store="prod",
                plan_id="P1",
                deployment="beta-us",
                definition="net",
                written_at=WRITTEN,
                size=len(body or b""),
                body=body,
            )
        )
        session.commit()


@pytest.fixture
def opted_in(client):  # noqa: F811
    client.app.state.reconciler.stores = {"prod": store(full_plans=True)}
    return client


def test_not_configured_is_off(client):  # noqa: F811
    page = client.get(PAGE).text
    assert '<span class="muted">off</span>' in page
    assert "Full plans are off" not in page
    assert 'aria-label="Plan view"' not in page


def test_off_for_the_store(client):  # noqa: F811
    client.app.state.reconciler.stores = {"prod": store(full_plans=False)}
    page = client.get(PAGE).text
    assert "Full plans are off for store prod." in page
    assert "attribute and output values are not recorded" in page


def test_a_group_wins_over_the_store(opted_in, sessions):  # noqa: F811
    keep(sessions, encode(PLAN))
    opted_in.app.state.groups = Groups(
        GroupsFile(
            groups=[Group(name="Prod", full_plans=False)],
            rules=[Rule(match="beta-us", group="Prod")],
        )
    )
    page = opted_in.get(PAGE).text
    assert "Full plans are off for group Prod." in page
    assert 'class="rc"' not in page
    assert opted_in.get(f"/api/v1{PAGE}/json").status_code == 404


def test_the_full_plan(opted_in, sessions):  # noqa: F811
    keep(sessions, encode(PLAN))
    page = opted_in.get(PAGE).text
    assert (
        '<a href="/plans/prod/P1?mode=full" aria-current="true">Full plan</a>' in page
    )
    assert 'data-filter-text="aws_instance.web" open' in page
    assert '<span class="sr-only">changed: </span>' in page
    assert "oninput" not in page and "onclick" not in page
    assert "delete, create · 1 attribute · because `ami` forces it" in page
    assert '<span class="v-new">&#34;&lt;script&gt;x&lt;/script&gt;&#34;</span>' in page
    assert '<span class="force">forces replacement</span>' in page
    assert '<span class="v-unk">(known after apply)</span>' in page
    assert "1 unchanged attribute hidden" in page
    assert "Plan JSON written 2026-12-10 14:03" in page
    assert 'href="/api/v1/plans/prod/P1/json"' in page
    assert '<span class="muted">· store prod</span>' in page
    every = opted_in.get(PAGE, params={"mode": "full", "attrs": "all"}).text
    assert '<span class="v-ctx">&#34;web&#34;</span>' in every
    assert 'href="/plans/prod/P1?mode=full&amp;attrs=all" aria-current="true"' in every
    summary = opted_in.get(PAGE, params={"mode": "summary"}).text
    assert 'class="rc"' not in summary
    assert "has counts but no resource addresses" in summary


@pytest.mark.parametrize(
    "body, note, title",
    [
        (None, "its JSON is over this console", "Full plan over the size limits"),
        (b"not gzip", "can't read the JSON it kept", "Full plan unreadable"),
    ],
)
def test_a_full_plan_that_cannot_be_shown(
    opted_in, sessions, body, note, title  # noqa: F811
):
    keep(sessions, body)
    page = opted_in.get(PAGE).text
    assert note in page
    assert f'<span class="off" aria-disabled="true" title="{title}">' in page
    assert '<a href="/plans/prod/P1?mode=summary" aria-current="true">' in page


def test_a_missing_full_plan(opted_in):  # noqa: F811
    page = opted_in.get(PAGE).text
    assert "The full plan isn't available" in page
    assert "Why a full plan can be missing" in page
    assert "has counts but no resource addresses" in page


def test_download(opted_in, sessions):  # noqa: F811
    assert opted_in.get(f"/api/v1{PAGE}/json").status_code == 404
    keep(sessions, encode(PLAN))
    response = opted_in.get(f"/api/v1{PAGE}/json")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["content-disposition"] == 'attachment; filename="P1.json"'
    assert response.json() == json.loads(gzip.decompress(encode(PLAN)))
    assert opted_in.get("/api/v1/plans/prod/NOPE/json").status_code == 404


def test_summary_does_not_build_the_diff(opted_in, sessions, mocker):  # noqa: F811
    keep(sessions, encode(PLAN))
    build = mocker.patch("tfworker_console.fullplan.build")
    page = opted_in.get(PAGE, params={"mode": "summary", "show": "all"}).text
    build.assert_not_called()
    assert 'href="/plans/prod/P1?mode=full">Full plan</a>' in page
    assert 'href="/plans/prod/P1?mode=summary&amp;show=all" aria-current="true"' in page


def test_full_mode_without_a_kept_plan_is_the_summary(opted_in):  # noqa: F811
    page = opted_in.get(PAGE, params={"mode": "full"}).text
    assert '<a href="/plans/prod/P1?mode=summary" aria-current="true">' in page


def test_json_of_another_deployment_is_not_shown(opted_in, sessions):  # noqa: F811
    keep(sessions, encode(PLAN))
    with sessions() as session:
        session.get(db.PlanJson, ("prod", "P1")).deployment = "alpha"
        session.commit()
    assert "The full plan isn't available" in opted_in.get(PAGE).text
    assert opted_in.get(f"/api/v1{PAGE}/json").status_code == 404


def test_many_changes_are_cut(opted_in, sessions, monkeypatch):  # noqa: F811
    from tfworker_console import queries

    monkeypatch.setattr(queries, "MAX_CHANGES", 1)
    many = {**PLAN, "resource_changes": PLAN["resource_changes"] * 3}
    keep(sessions, encode(many))
    page = opted_in.get(PAGE).text
    assert page.count('class="rc"') == 2
    assert "2 more resource changes not shown" in page


def test_download_without_gzip(opted_in, sessions):  # noqa: F811
    keep(sessions, encode(PLAN))
    plain = opted_in.get(f"/api/v1{PAGE}/json", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers
    assert plain.content == gzip.decompress(encode(PLAN))
    assert plain.headers["cache-control"] == "private, no-store"
    assert plain.headers["vary"] == "Accept-Encoding"
    zipped = opted_in.get(f"/api/v1{PAGE}/json", headers={"Accept-Encoding": "gzip"})
    assert zipped.headers["content-encoding"] == "gzip"


def test_download_of_unreadable_json(opted_in, sessions):  # noqa: F811
    keep(sessions, b"not gzip")
    response = opted_in.get(
        f"/api/v1{PAGE}/json", headers={"Accept-Encoding": "identity"}
    )
    assert response.status_code == 500


@pytest.mark.parametrize("case", ["demo", "removed", "too_large", "scope"])
def test_download_refused(opted_in, sessions, case):  # noqa: F811
    keep(sessions, None if case == "too_large" else encode(PLAN))
    if case == "demo":
        opted_in.app.state.reconciler = None
    if case == "removed":
        opted_in.app.state.reconciler.stores = {}
    params = {"store": "dev"} if case == "scope" else {}
    assert opted_in.get(f"/api/v1{PAGE}/json", params=params).status_code == 404
    if case == "scope":
        assert opted_in.get(PAGE, params=params).status_code == 404


def test_the_plan_script(client):  # noqa: F811
    script = client.get("/static/plan.js")
    assert script.headers["content-type"].startswith("text/javascript")
    assert "data-filter" in script.text
