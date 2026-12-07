import pytest
from pydantic import ValidationError

from tfworker.custom_types.config_file import ConfigFile, DefinitionsSource


class TestDefinitionsSources:
    def test_defaults_to_empty(self):
        assert ConfigFile().definitions_sources == {}

    def test_accepts_sources(self):
        cfg = ConfigFile.model_validate(
            {
                "definitions_sources": {
                    "catalog": {
                        "path": "git@github.com:example/service-catalog.git",
                        "remote_path_options": {"branch": "main"},
                        "command": "bin/list-definitions",
                        "after": "network",
                    }
                }
            }
        )
        source = cfg.definitions_sources["catalog"]
        assert isinstance(source, DefinitionsSource)
        assert source.remote_path_options.branch == "main"
        assert source.after == "network"

    def test_optional_fields(self):
        source = DefinitionsSource(path="./catalog", command="run")
        assert source.remote_path_options is None
        assert source.after is None

    def test_rejects_unknown_key(self):
        with pytest.raises(ValidationError):
            ConfigFile.model_validate(
                {
                    "definitions_sources": {
                        "catalog": {"path": "./c", "command": "run", "bogus": 1}
                    }
                }
            )

    def test_requires_command(self):
        with pytest.raises(ValidationError):
            DefinitionsSource(path="./catalog")


class TestReporting:
    def test_off_by_default(self):
        assert ConfigFile().reporting is None

    def test_empty_block_turns_it_on_with_defaults(self):
        reporting = ConfigFile(reporting={}).reporting
        assert reporting.resources and reporting.state_serials
        assert reporting.status_retries == 5
        assert reporting.backend_plans_only is True
        assert not ConfigFile(
            reporting={"backend_plans_only": False}
        ).reporting.backend_plans_only

    def test_rejects_unknown_key_and_bad_retries(self):
        with pytest.raises(ValidationError):
            ConfigFile(reporting={"bogus": 1})
        with pytest.raises(ValidationError):
            ConfigFile(reporting={"status_retries": 0})

    def test_metadata_defaults_to_empty(self):
        assert ConfigFile(reporting={}).reporting.metadata == {}
        assert ConfigFile(reporting={"metadata": None}).reporting.metadata == {}

    def test_metadata_drops_nulls_and_keeps_empty_strings(self):
        reporting = ConfigFile(
            reporting={
                "metadata": {
                    "pipeline": "4821",
                    "unset": None,
                    "requested_by": "",
                    "attempt": 2,
                    "ratio": 0.5,
                    "retry": False,
                }
            }
        ).reporting
        assert reporting.metadata == {
            "pipeline": "4821",
            "requested_by": "",
            "attempt": 2,
            "ratio": 0.5,
            "retry": False,
        }
        assert reporting.metadata["retry"] is False

    @pytest.mark.parametrize("value", [{"nested": 1}, [1, 2]])
    def test_metadata_refuses_nested_values(self, value):
        with pytest.raises(ValidationError, match="strings, numbers or booleans"):
            ConfigFile(reporting={"metadata": {"key": value}})

    def test_metadata_refuses_dates_with_a_hint(self):
        import datetime

        with pytest.raises(ValidationError, match="quote dates"):
            ConfigFile(reporting={"metadata": {"built": datetime.date(2026, 12, 5)}})

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_metadata_refuses_non_finite_numbers(self, value):
        with pytest.raises(ValidationError, match="finite"):
            ConfigFile(reporting={"metadata": {"ratio": value}})

    @pytest.mark.parametrize("key", [1, True, None])
    def test_metadata_refuses_non_string_keys(self, key):
        with pytest.raises(ValidationError, match="keys must be strings"):
            ConfigFile(reporting={"metadata": {key: "a"}})

    def test_metadata_joins_surrogate_pairs(self):
        reporting = ConfigFile(
            reporting={"metadata": {"note": "deploy \ud83d\ude80"}}
        ).reporting
        assert reporting.metadata["note"] == "deploy \U0001f680"
        assert reporting.model_dump_json()

    def test_metadata_refuses_lone_surrogates(self):
        with pytest.raises(ValidationError, match="unicode"):
            ConfigFile(reporting={"metadata": {"note": "\ud83d"}})

    def test_metadata_must_be_a_map(self):
        with pytest.raises(ValidationError):
            ConfigFile(reporting={"metadata": ["a"]})

    def test_frozen_with_the_config(self):
        config = ConfigFile(reporting={"resources": False}).freeze()
        with pytest.raises(Exception):
            config.reporting.resources = True
