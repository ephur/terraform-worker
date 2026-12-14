from datetime import datetime, timezone

import pytest

from tfworker.report import layout
from tfworker.report.ulid import new_ulid, ulid_time

AT = datetime(2026, 12, 11, 4, 5, 6, 789000, tzinfo=timezone.utc)
ID = new_ulid(int(AT.timestamp() * 1000))


def test_ulid_time_round_trips():
    assert ulid_time(ID) == AT
    assert ulid_time(ID.lower()) == AT
    assert layout.month(ID) == "2026/12"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plan-1",
        "U" * 26,
        "!" + ID[1:],
        ID[:20] + "/../x",
        "8" + ID[1:],
        "7" + "Z" * 25,
    ],
)
def test_not_a_ulid(value):
    with pytest.raises(ValueError, match="is not a ULID"):
        ulid_time(value)


def test_paths():
    assert layout.status("net") == "live/status/net.json"
    assert layout.run_record(ID) == f"history/2026/12/runs/{ID}.json"


def test_plan_paths():
    assert (
        layout.plan_record("net", ID) == f"history/2026/12/plans/net/{ID}/manifest.json"
    )
    assert layout.pending() == "live/pending/"
    assert layout.pending("net") == "live/pending/net/"
    assert layout.plan_log("net", ID) == f"history/2026/12/plans/net/{ID}/plan.log"
    assert layout.plan_json("net", ID) == (
        f"history/2026/12/plans/net/{ID}/plan.json.gz"
    )
    assert layout.plan_file("net", ID) == f"live/plans/net/{ID}.tfplan"
    assert layout.slot("net") == "live/slots/net/default"
    assert layout.slot("net", "r-1") == "live/slots/net/run/r-1"
    with pytest.raises(ValueError):
        layout.plan_record("net", "plan-1")


def test_tagging():
    assert layout.tagging(layout.run_record(ID)) == "tfworker-retention=history"
    assert layout.tagging(layout.plan_record("net", ID)) == "tfworker-retention=history"
    assert layout.tagging(layout.pending("net") + ID) == "tfworker-retention=plan"
    assert layout.tagging(layout.plan_file("net", ID)) == "tfworker-retention=plan"
    assert layout.tagging(layout.slot("net")) == "tfworker-retention=plan"
    assert layout.tagging(layout.plan_log("net", ID)) == "tfworker-retention=history"
    assert layout.tagging(layout.plan_json("net", ID)) == "tfworker-retention=history"
    assert layout.tagging(layout.status("net")) == ""
    assert layout.tagging("live/other/x") == ""
