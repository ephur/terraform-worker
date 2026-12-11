from datetime import datetime, timezone

import pytest

from tfworker.report import layout
from tfworker.report.ulid import new_ulid

AT = datetime(2026, 12, 11, 4, 5, 6, 789000, tzinfo=timezone.utc)
ID = new_ulid(int(AT.timestamp() * 1000))


def test_ulid_time_round_trips():
    assert layout.ulid_time(ID) == AT
    assert layout.ulid_time(ID.lower()) == AT
    assert layout.month(ID) == "2026/12"


@pytest.mark.parametrize("value", ["", "plan-1", "U" * 26, "!" + ID[1:]])
def test_not_a_ulid(value):
    with pytest.raises(ValueError):
        layout.ulid_time(value)


def test_live_paths():
    assert layout.status("net") == "live/status/net.json"
    assert layout.pending() == "live/pending/"
    assert layout.pending("net") == "live/pending/net/"
    assert layout.plan_file("net", ID) == f"live/plans/net/{ID}.tfplan"
    assert layout.slot("net") == "live/slots/net/default"
    assert layout.slot("net", "r-1") == "live/slots/net/run/r-1"


def test_history_paths():
    assert layout.run_record(ID) == f"history/2026/12/runs/{ID}.json"
    folder = f"history/2026/12/plans/net/{ID}"
    assert layout.plan_dir("net", ID) == folder
    assert layout.plan_record("net", ID) == f"{folder}/manifest.json"
    assert layout.plan_log("net", ID) == f"{folder}/plan.log"
