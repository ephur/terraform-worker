import gzip

import pytest
from test_actions import PLAN_1, manifest
from test_full_plans import REF, client, keep, world  # noqa: F401
from test_reconcile import aws  # noqa: F401
from test_reconcile import engine  # noqa: F401
from test_reconcile import sessions  # noqa: F401
from tfworker.report.plan_json import encode

from tfworker_console import fullplans
from tfworker_console.groups import Group, Groups, GroupsFile, Rule

PAGE = f"/plans/prod/{PLAN_1}"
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


@pytest.fixture
def page(world, client):  # noqa: F811
    world.add_plan(manifest())
    world.reconcile()
    return client


def test_off_for_the_store(page):
    page.app.state.full_plans.stores["prod"].full_plans = False
    html = page.get(PAGE).text
    assert "Full plans are off for store prod." in html
    assert "attribute and output values are not recorded" in html
    assert 'aria-label="Plan view"' not in html
    assert '<span class="muted">off</span>' in html


def test_without_a_reader_it_is_off(page):
    page.app.state.full_plans = None
    html = page.get(PAGE).text
    assert '<span class="muted">off</span>' in html
    assert "Full plans are off" not in html


def test_a_group_wins_over_the_store(page, world):  # noqa: F811
    keep(world, encode(PLAN))
    page.app.state.full_plans.groups = Groups(
        GroupsFile(
            groups=[Group(name="Prod", full_plans=False)],
            rules=[Rule(match="east", group="Prod")],
        )
    )
    html = page.get(PAGE).text
    assert "Full plans are off for group Prod." in html
    assert 'class="rc"' not in html


def test_the_full_plan(page, world):  # noqa: F811
    keep(world, encode(PLAN))
    html = page.get(PAGE).text
    assert f'<a href="{PAGE}?mode=full" aria-current="true">Full plan</a>' in html
    assert 'data-filter-text="aws_instance.web" open' in html
    assert '<span class="sr-only">changed: </span>' in html
    assert "oninput" not in html and "onclick" not in html
    assert "delete, create · 1 attribute · because `ami` forces it" in html
    assert '<span class="v-new">&#34;&lt;script&gt;x&lt;/script&gt;&#34;</span>' in html
    assert '<span class="force">forces replacement</span>' in html
    assert '<span class="v-unk">(known after apply)</span>' in html
    assert "1 unchanged attribute hidden" in html
    assert "Plan JSON written " in html
    assert 'hx-history="false"' in html
    assert page.get(PAGE).headers["cache-control"] == "private, no-store"
    assert f'href="/api/v1{PAGE}/json"' in html
    assert '<span class="muted">· store prod</span>' in html
    every = page.get(PAGE, params={"mode": "full", "attrs": "all"}).text
    assert '<span class="v-ctx">&#34;web&#34;</span>' in every
    assert f'href="{PAGE}?mode=full&amp;attrs=all" aria-current="true"' in every
    summary = page.get(PAGE, params={"mode": "summary"}).text
    assert 'class="rc"' not in summary


@pytest.mark.parametrize(
    "body, note, title",
    [
        (b"x" * (1024**2 + 1), "its JSON is over", "Full plan over the size limits"),
        (b"not gzip", "can't read its JSON from the store", "Full plan unreadable"),
        (
            gzip.compress(b"[" * 100000 + b"]" * 100000, mtime=0),
            "can't read its JSON from the store",
            "Full plan unreadable",
        ),
    ],
)
def test_a_plan_that_cannot_be_shown(page, world, body, note, title):  # noqa: F811
    keep(world, body)
    html = page.get(PAGE).text
    assert note in html
    assert (
        f'<span class="off" role="link" aria-disabled="true" title="{title}">' in html
    )
    assert f'<span class="sr-only"> ({title})</span>' in html
    assert f'<a href="{PAGE}?mode=summary" aria-current="true">' in html


def test_a_missing_full_plan(page):
    html = page.get(PAGE, params={"mode": "full"}).text
    assert "The full plan isn't available" in html
    assert "Why a full plan can be missing" in html
    assert "lifecycle rule has expired" in html
    assert 'title="No full plan in the store"' in html
    assert f'<a href="{PAGE}?mode=summary" aria-current="true">' in html


def test_summary_only_checks_the_store(page, world):  # noqa: F811
    keep(world, encode(PLAN))
    real = page.app.state.full_plans._client_for

    class HeadOnly:
        def __init__(self, store):
            self.client = real(store)

        def head_object(self, **kwargs):
            return self.client.head_object(**kwargs)

    page.app.state.full_plans._client_for = HeadOnly
    html = page.get(PAGE, params={"mode": "summary", "show": "all"}).text
    assert f'href="{PAGE}?mode=full">Full plan</a>' in html
    assert f'href="{PAGE}?mode=summary&amp;show=all" aria-current="true"' in html


def test_many_changes_are_cut(page, world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fullplans, "MAX_CHANGES", 1)
    keep(world, encode({**PLAN, "resource_changes": PLAN["resource_changes"] * 3}))
    html = page.get(PAGE).text
    assert html.count('class="rc"') == 2
    assert "2 more resource changes not shown" in html


def test_the_plan_script(page):
    script = page.get("/static/plan.js")
    assert script.headers["content-type"].startswith("text/javascript")
    assert "data-filter" in script.text
    assert page.get("/static/nope.js").status_code == 404


def test_a_busy_console(page, world, monkeypatch):  # noqa: F811
    keep(world, encode(PLAN))
    monkeypatch.setattr(fullplans, "WAIT", 0)
    reader = page.app.state.full_plans
    for _ in range(fullplans.READERS):
        reader._reading.acquire()
    try:
        response = page.get(PAGE)
        assert "the console is reading other full plans" in response.text
        assert "cache-control" not in response.headers
        assert 'title="Full plan not read, the console is busy"' in response.text
        download = page.get(f"/api/v1{PAGE}/json")
        assert download.status_code == 503
        assert download.headers["retry-after"] == "10"
    finally:
        for _ in range(fullplans.READERS):
            reader._reading.release()
    assert 'class="rc"' in page.get(PAGE).text


def test_off_never_waits_for_a_reader(page, world, monkeypatch):  # noqa: F811
    keep(world, encode(PLAN))
    monkeypatch.setattr(fullplans, "WAIT", 0)
    reader = page.app.state.full_plans
    monkeypatch.setattr(reader, "setting", lambda store, deployment: (False, None))
    for _ in range(fullplans.READERS):
        reader._reading.acquire()
    try:
        response = page.get(PAGE)
        assert "the console is busy" not in response.text
        assert reader.download(REF, gzipped=True) == ("off", None)
    finally:
        for _ in range(fullplans.READERS):
            reader._reading.release()


def test_another_group_never_reads_the_store(page, world):  # noqa: F811
    from tfworker_console.auth import Grant, Principal
    from tfworker_console.security import require_viewer

    keep(world, encode(PLAN))
    page.app.state.full_plans._client_for = lambda s: pytest.fail("read the store")
    scoped = Principal("v", "user", [Grant("viewer", frozenset({"Sandbox"}))])
    page.app.dependency_overrides[require_viewer] = lambda: scoped
    assert page.get(PAGE).status_code == 404


def test_without_a_write_time(page, world, monkeypatch):  # noqa: F811
    keep(world, encode(PLAN))
    reader = page.app.state.full_plans
    real = reader.body

    def body(plan, read=True):
        state, data, _ = real(plan, read)
        return state, data, None

    monkeypatch.setattr(reader, "body", body)
    html = page.get(PAGE).text
    assert 'class="rc"' in html
    assert "Plan JSON written" not in html


def test_a_move_in_the_full_plan(page, world):  # noqa: F811
    move = {
        "address": "module.vpc.aws_subnet.a",
        "previous_address": "aws_subnet.a",
        "mode": "managed",
        "change": {"actions": ["no-op"], "before": {"id": "s-1"}},
    }
    keep(world, encode({"resource_changes": [move]}))
    html = page.get(PAGE).text
    assert 'data-filter-text="module.vpc.aws_subnet.a aws_subnet.a"' in html
    assert '<span class="sym a-move" aria-hidden="true">⇢</span>' in html
    assert "moved from aws_subnet.a · no changes" in html
