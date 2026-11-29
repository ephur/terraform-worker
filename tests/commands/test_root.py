from tfworker.cli_options import CLIOptionsRoot
from tfworker.commands.root import RootCommand
from tfworker.copier import GitCopier


class TestRootHelpers:
    def test_resolve_working_dir_tmp(self, tmp_path, mocker):
        mocker.patch("tempfile.mkdtemp", return_value=str(tmp_path))
        reg = mocker.patch("atexit.register")
        assert RootCommand._resolve_working_dir(None) == tmp_path
        reg.assert_called_once()

    def test_resolve_working_dir_tmp_exists(self, mocker):
        """The temporary working dir must still exist after it is resolved (#181)."""
        mocker.patch("atexit.register")
        wd = RootCommand._resolve_working_dir(None)
        try:
            assert wd.is_dir()
        finally:
            wd.rmdir()

    def test_prepare_template_vars_value_with_equals(self):
        """A config var whose value contains '=' keeps the whole value (#187)."""
        opts = CLIOptionsRoot(config_file=[], config_var=["token=YWJj==", "u=a?b=c"])
        res = RootCommand._prepare_template_vars(opts, "dep")
        assert res["token"] == "YWJj=="
        assert res["u"] == "a?b=c"

    def test_prepare_template_vars(self):
        opts = CLIOptionsRoot(
            config_file=[], aws_region="us-east-1", config_var=["foo=bar"]
        )
        res = RootCommand._prepare_template_vars(opts, "dep")
        assert res["aws_region"] == "us-east-1"
        assert res["foo"] == "bar"

    def test_prepare_template_vars_includes_deployment(self):
        opts = CLIOptionsRoot(config_file=[], aws_region="us-east-1")
        res = RootCommand._prepare_template_vars(opts, "my-deployment")
        assert res["deployment"] == "my-deployment"

    def test_prepare_template_vars_deployment_beats_config_var(self):
        opts = CLIOptionsRoot(config_file=[], config_var=["deployment=other"])
        res = RootCommand._prepare_template_vars(opts, "my-deployment")
        assert res["deployment"] == "my-deployment"


class TestRootCommandInit:
    def test_load_config_arguments(self, mocker, tmp_path, mock_app_state):
        repo = tmp_path / "repo"
        work = tmp_path / "work"
        repo.mkdir()
        work.mkdir()
        mock_app_state.root_options = CLIOptionsRoot(
            config_file=[], working_dir=str(work), repository_path=str(repo)
        )
        load = mocker.patch("tfworker.commands.root.load_config")
        mocker.patch("tfworker.commands.root.resolve_model_with_cli_options")

        RootCommand(deployment="dep")

        assert load.call_args.args[1]["deployment"] == "dep"
        assert load.call_args.kwargs == {
            "deployment": "dep",
            "repository_path": str(repo),
        }
        assert mock_app_state.loaded_config == load.return_value
        assert GitCopier._cache_parent == work

    def test_sources_leave_working_dir_empty(
        self, mocker, tmp_path, mock_app_state, definitions_source, work_dir
    ):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "terraform:\n"
            "  definitions_sources:\n"
            "    local:\n"
            "      path: catalog\n"
            "      command: bin/list-definitions\n"
        )
        mock_app_state.root_options = CLIOptionsRoot(
            config_file=[str(cfg)],
            working_dir=str(work_dir),
            repository_path=str(tmp_path),
        )
        mocker.patch("tfworker.commands.root.resolve_model_with_cli_options")

        RootCommand(deployment="dep")

        assert "generated" in mock_app_state.loaded_config.definitions
        assert list(work_dir.iterdir()) == []
        CLIOptionsRoot(config_file=[str(cfg)], working_dir=str(work_dir))
