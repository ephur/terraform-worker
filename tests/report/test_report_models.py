import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tfworker.report import (
    BackendLocation,
    ChangeSummary,
    DefinitionResult,
    DefinitionStatus,
    OutputChange,
    PhaseResult,
    Provenance,
    RunRecord,
    new_ulid,
)
from tfworker.report.schema import file_name, json_schemas, main, write_schemas
from tfworker.report.status import merge_status

T0 = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
LOC = BackendLocation(
    backend="s3",
    account_id="123456789012",
    region="us-east-1",
    bucket="b",
    state_key="p/def1/terraform.tfstate",
)


class TestUlid:
    def test_shape_and_order(self):
        a = new_ulid(1_000, b"\x00" * 10)
        b = new_ulid(1_001, b"\x00" * 10)
        assert len(a) == 26
        assert a < b
        assert new_ulid(0, b"\x00" * 10) == "0" * 26
        assert len(new_ulid()) == 26

    @pytest.mark.parametrize(
        "ts,entropy", [(-1, b"\x00" * 10), (2**48, b"\x00" * 10), (1, b"\x00")]
    )
    def test_invalid(self, ts, entropy):
        with pytest.raises(ValueError):
            new_ulid(ts, entropy)


class TestChangeSummary:
    def test_from_plan_json(self):
        plan = {
            "resource_changes": [
                {
                    "address": "a.new",
                    "change": {"actions": ["create"], "after": {"secret": "x"}},
                },
                {"address": "a.mod", "change": {"actions": ["update"]}},
                {"address": "a.gone", "change": {"actions": ["delete"]}},
                {"address": "a.swap", "change": {"actions": ["delete", "create"]}},
                {"address": "a.same", "change": {"actions": ["no-op"]}},
                {"address": "data.x", "change": {"actions": ["read"]}},
                {
                    "address": "a.imp",
                    "change": {"actions": ["no-op"], "importing": {"id": "i-1"}},
                },
            ]
        }
        summary = ChangeSummary.from_plan_json(plan)
        assert (summary.add, summary.change, summary.destroy, summary.import_) == (
            2,
            1,
            2,
            1,
        )
        assert summary.total == 6
        assert [r.address for r in summary.resources] == [
            "a.new",
            "a.mod",
            "a.gone",
            "a.swap",
            "a.imp",
        ]
        dumped = summary.model_dump_json(by_alias=True)
        assert "secret" not in dumped
        assert '"import":1' in dumped
        assert summary.counts_only().resources == []

    def test_from_plan_json_moves(self):
        plan = {
            "resource_changes": [
                {
                    "address": "a.new_name",
                    "previous_address": "a.old_name",
                    "change": {"actions": ["no-op"]},
                },
                {
                    "address": "a.moved_and_changed",
                    "previous_address": "a.before",
                    "change": {"actions": ["update"]},
                },
                {
                    "address": "a.same",
                    "previous_address": "a.same",
                    "change": {"actions": ["no-op"]},
                },
                {
                    "address": "a.odd",
                    "previous_address": 5,
                    "change": {"actions": ["no-op"]},
                },
                {
                    "address": "a.empty",
                    "previous_address": "",
                    "change": {"actions": ["update"]},
                },
                {
                    "address": "data.d.new",
                    "previous_address": "data.d.old",
                    "change": {"actions": ["read"]},
                },
                {
                    "address": "a.swapped",
                    "previous_address": "a.swap_old",
                    "change": {"actions": ["delete", "create"]},
                },
                {
                    "address": "a.imported",
                    "previous_address": "a.imp_old",
                    "change": {"actions": ["no-op"], "importing": {"id": "i-1"}},
                },
            ]
        }
        summary = ChangeSummary.from_plan_json(plan)
        assert (
            summary.add,
            summary.change,
            summary.destroy,
            summary.import_,
            summary.move,
        ) == (1, 2, 1, 1, 4)
        assert [(r.address, r.moved_from) for r in summary.resources] == [
            ("a.new_name", "a.old_name"),
            ("a.moved_and_changed", "a.before"),
            ("a.empty", None),
            ("a.swapped", "a.swap_old"),
            ("a.imported", "a.imp_old"),
        ]
        dumped = summary.model_dump(by_alias=True)
        assert dumped["resources"][2]["moved_from"] is None
        assert ChangeSummary.model_validate(dumped) == summary

    def test_a_move_only_plan_has_changes(self):
        summary = ChangeSummary.from_plan_json(
            {
                "resource_changes": [
                    {
                        "address": "a.new",
                        "previous_address": "a.old",
                        "change": {"actions": ["no-op"]},
                    }
                ]
            }
        )
        assert summary.total == 0
        assert summary.has_changes
        assert summary.counts_only().move == 1

    def test_from_plan_json_outputs(self):
        plan = {
            "output_changes": {
                "zone_id": {"actions": ["update"], "before": "a", "after": "b"},
                "added": {"actions": ["create"], "after": "secret-ish"},
                "removed": {"actions": ["delete"], "before": "x"},
                "same": {"actions": ["no-op"], "before": "y", "after": "y"},
                "odd": None,
            }
        }
        plan["output_changes"].update(
            {
                "nested": {
                    "actions": ["create"],
                    "after": {"key": "nested-value"},
                    "after_unknown": {"key": False},
                    "after_sensitive": {"key": True},
                },
                "empty": {"actions": []},
                "missing": {"before": "z"},
                "bad_actions": {"actions": "update"},
            }
        )
        summary = ChangeSummary.from_plan_json(plan)
        assert [(o.name, o.actions) for o in summary.outputs] == [
            ("added", ["create"]),
            ("nested", ["create"]),
            ("removed", ["delete"]),
            ("zone_id", ["update"]),
        ]
        assert summary.total == 0
        assert summary.output_changes == 4
        assert summary.has_changes
        dumped = summary.model_dump(mode="json", by_alias=True)
        assert all(set(o) == {"name", "actions"} for o in dumped["outputs"])
        text = summary.model_dump_json(by_alias=True)
        for value in ('"a"', '"b"', "secret-ish", '"x"', '"y"', "nested-value"):
            assert value not in text
        counts = summary.counts_only()
        assert counts.outputs == []
        assert counts.output_changes == 4

    @pytest.mark.parametrize("outputs", [None, [], ["x"], "x", {"x": "update"}])
    def test_from_plan_json_odd_outputs(self, outputs):
        summary = ChangeSummary.from_plan_json({"output_changes": outputs})
        assert summary.outputs == []
        assert not summary.has_changes

    def test_output_change_drops_values(self):
        change = OutputChange.model_validate(
            {"name": "n", "actions": ["update"], "after": "v"}
        )
        assert change.model_dump() == {"name": "n", "actions": ["update"]}

    def test_empty_plan(self):
        assert ChangeSummary.from_plan_json({}).total == 0

    def test_location_identity(self):
        assert LOC.identity == "s3/123456789012/us-east-1/b/p/def1/terraform.tfstate"
        bare = BackendLocation(backend="s3", state_key="k")
        assert bare.identity == "s3////k"


def _run(run_id="r1", at=T0, storage="backend", **phases):
    result = DefinitionResult(
        definition="def1",
        state=LOC,
        changes=phases.pop("changes", None),
        base_lineage="lin",
        base_serial=4,
        applied_serial=phases.pop("applied_serial", None),
    )
    offset = 0
    for action, status in phases.items():
        offset += 60
        result.phases[action] = PhaseResult(
            action=action,
            status=status,
            started_at=at + timedelta(seconds=offset - 30),
            finished_at=at + timedelta(seconds=offset),
            duration_seconds=30,
            reason="boom" if status == "failed" else None,
        )
    run = RunRecord(
        record_id=f"rec-{run_id}",
        run_id=run_id,
        deployment="dep",
        started_at=at,
        finished_at=at + timedelta(minutes=10),
        status="failed" if result.failed else "succeeded",
        provenance=Provenance(plan_storage=storage, labels={"o": "ci"}),
        definitions=[result],
    )
    return run, result


CHANGES = ChangeSummary(add=1)


class TestMergeStatus:
    def test_plan_with_changes_is_pending(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        assert status.last_plan.run_id == "r1"
        assert status.last_plan.changes.add == 1
        assert status.last_plan.base_serial == 4
        assert status.last_plan.labels == {"o": "ci"}
        assert status.pending_plan.run_id == "r1"
        assert status.last_apply is None
        assert status.last_failure is None

    @pytest.mark.parametrize("storage", ["local", "run"])
    def test_not_pending(self, storage):
        run, result = _run(storage=storage, plan="succeeded", changes=CHANGES)
        assert merge_status(None, run, result, T0).pending_plan is None

    def test_output_only_plan_is_pending(self):
        changes = ChangeSummary.from_plan_json(
            {"output_changes": {"zone_id": {"actions": ["update"]}}}
        ).counts_only()
        run, result = _run(plan="succeeded", changes=changes)
        status = merge_status(None, run, result, T0)
        assert status.pending_plan.run_id == "r1"
        assert status.pending_plan.changes.output_changes == 1

    def test_move_only_plan_is_pending(self):
        run, result = _run(plan="succeeded", changes=ChangeSummary(move=1))
        assert merge_status(None, run, result, T0).pending_plan.run_id == "r1"

    def test_no_changes_not_pending(self):
        run, result = _run(plan="succeeded", changes=ChangeSummary())
        assert merge_status(None, run, result, T0).pending_plan is None

    def test_apply_clears_pending(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        run2, result2 = _run(
            "r2", T0 + timedelta(hours=1), apply="succeeded", applied_serial=5
        )
        status = merge_status(status, run2, result2, T0 + timedelta(hours=1))
        assert status.pending_plan is None
        assert status.last_apply.applied_serial == 5
        assert status.last_apply.changes is None
        assert status.last_plan.run_id == "r1"
        assert status.updated_by_run == "r2"

    def test_plan_and_apply_in_one_run(self):
        run, result = _run(plan="succeeded", apply="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        assert status.pending_plan is None
        assert status.last_apply.status == "succeeded"

    def test_phases_fold_in_run_order_whatever_the_map_order(self):
        run, result = _run(plan="succeeded", apply="succeeded", changes=CHANGES)
        result.phases = dict(reversed(list(result.phases.items())))
        assert list(result.phases) == ["apply", "plan"]
        status = merge_status(None, run, result, T0)
        assert status.pending_plan is None
        assert status.last_apply.status == "succeeded"

    def test_failure(self):
        run, result = _run(plan="succeeded", apply="failed", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        assert status.last_failure.action == "apply"
        assert status.last_failure.reason == "boom"
        assert status.last_apply.status == "failed"
        assert status.pending_plan.run_id == "r1"

    def test_failed_plan_is_not_pending(self):
        run, result = _run(plan="failed")
        status = merge_status(None, run, result, T0)
        assert status.pending_plan is None
        assert status.last_plan.status == "failed"

    def test_skipped_phases_are_ignored(self):
        run, result = _run(plan="skipped")
        status = merge_status(None, run, result, T0)
        assert status.last_plan is None

    def test_late_plan_does_not_return_after_apply(self):
        """A run that planned before another run applied finishes last."""
        applied, applied_result = _run(
            "b",
            T0 + timedelta(hours=1),
            plan="succeeded",
            apply="succeeded",
            changes=CHANGES,
        )
        status = merge_status(None, applied, applied_result, T0)
        late, late_result = _run("a", T0, plan="succeeded", changes=CHANGES)
        status = merge_status(status, late, late_result, T0 + timedelta(hours=2))
        assert status.pending_plan is None
        late, late_result = _run("a2", T0, plan="succeeded", changes=CHANGES)
        assert merge_status(status, late, late_result, T0).pending_plan is None

    def test_no_change_plan_clears_older_pending(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        later, later_result = _run(
            "r2",
            T0 + timedelta(hours=1),
            storage="local",
            plan="succeeded",
            changes=ChangeSummary(),
        )
        assert merge_status(status, later, later_result, T0).pending_plan is None

    def test_unknown_changes_leave_pending(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        later, later_result = _run(
            "r2",
            T0 + timedelta(hours=1),
            plan="succeeded",
            changes=None,
        )
        status = merge_status(status, later, later_result, T0)
        assert status.pending_plan.run_id == "r1"
        assert status.last_plan.run_id == "r2"

    def test_unknown_fields_survive(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        data = json.loads(
            merge_status(None, run, result, T0).model_dump_json(by_alias=True)
        )
        data["future_field"] = {"x": 1}
        status = DefinitionStatus.model_validate(data)
        later, later_result = _run("r2", T0 + timedelta(hours=1), plan="succeeded")
        merged = merge_status(status, later, later_result, T0)
        assert json.loads(merged.model_dump_json(by_alias=True))["future_field"] == {
            "x": 1
        }

    def test_older_run_does_not_move_status_back(self):
        newer, newer_result = _run(
            "new", T0 + timedelta(hours=1), plan="succeeded", changes=CHANGES
        )
        status = merge_status(None, newer, newer_result, T0)
        older, older_result = _run(
            "old", T0, plan="succeeded", apply="succeeded", changes=CHANGES
        )
        status = merge_status(status, older, older_result, T0)
        assert status.last_plan.run_id == "new"
        assert status.pending_plan.run_id == "new"
        assert status.last_apply.run_id == "old"

    def test_naive_times_become_utc(self):
        run, result = _run(plan="succeeded")
        status = merge_status(None, run, result, datetime(2026, 11, 27, 12))
        assert status.updated_at.tzinfo is not None
        assert status.last_plan.at.tzinfo is not None
        phase = PhaseResult(
            action="plan", status="succeeded", started_at=datetime(2026, 1, 1)
        )
        assert phase.started_at.tzinfo is not None
        assert (
            RunRecord(
                record_id="x",
                run_id="x",
                deployment="d",
                started_at=datetime(2026, 1, 1),
                status="succeeded",
            ).started_at.tzinfo
            is not None
        )

    def test_round_trip(self):
        run, result = _run(plan="succeeded", changes=CHANGES)
        status = merge_status(None, run, result, T0)
        text = status.model_dump_json(by_alias=True)
        assert json.loads(text)["schema"] == "tfworker.status/v1"
        assert DefinitionStatus.model_validate_json(text) == status
        record = json.loads(run.model_dump_json(by_alias=True))
        assert record["schema"] == "tfworker.run/v1"
        assert RunRecord.model_validate(record) == run


class TestSchema:
    def test_ids(self):
        schemas = json_schemas()
        assert set(schemas) == {
            "tfworker.plan/v1",
            "tfworker.run/v1",
            "tfworker.status/v1",
        }
        assert schemas["tfworker.run/v1"]["$id"] == "tfworker.run/v1"
        assert file_name("tfworker.run/v1") == "run-v1.schema.json"

    def test_write(self, tmp_path):
        write_schemas(tmp_path / "out")
        main([str(tmp_path / "cli")])
        for directory in ("out", "cli"):
            assert json.loads((tmp_path / directory / "run-v1.schema.json").read_text())

    def test_published_schemas_are_current(self):
        published = Path(__file__).parents[2] / "docs" / "schemas"
        for schema_id, schema in json_schemas().items():
            on_disk = json.loads((published / file_name(schema_id)).read_text())
            assert (
                on_disk == schema
            ), f"run python -m tfworker.report.schema {published}"


def test_provenance_metadata_round_trips_types():
    from tfworker.report import Provenance

    source = Provenance(metadata={"s": "117", "b": False, "i": 1, "f": 1.0})
    back = Provenance.model_validate_json(source.model_dump_json())
    assert back.metadata == source.metadata
    assert [type(v) for v in back.metadata.values()] == [str, bool, int, float]
