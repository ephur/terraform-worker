"""Tests for tfworker.util.terraform's subprocess-driving functions."""

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import tfworker.util.terraform as tf_util
from tfworker.constants import TF_PROVIDER_DEFAULT_LOCKFILE
from tfworker.exceptions import TFWorkerException
from tfworker.providers.collection import ProvidersCollection
from tfworker.util.system import get_platform


@contextmanager
def fake_mirror_configuration(*args, **kwargs):
    yield "/tmp/mirror"


class TestMirrorProviders:
    def test_mirror_delegates_to_pipe_exec_logged(self, mocker):
        mocker.patch.object(
            tf_util.tfhelpers,
            "_write_mirror_configuration",
            side_effect=fake_mirror_configuration,
        )
        run = mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged", return_value=(0, b"", b"")
        )

        tf_util.mirror_providers("providers", "/bin/terraform", "/working", "/cache")

        kwargs = run.call_args.kwargs
        assert kwargs["label"] == "terraform providers mirror"
        assert kwargs["cwd"] == "/tmp/mirror"
        assert kwargs["extra"] == {"cache_dir": "/cache"}
        assert run.call_args.args[0] == "/bin/terraform providers mirror /cache"

    def test_mirror_raises_on_failure(self, mocker):
        mocker.patch.object(
            tf_util.tfhelpers,
            "_write_mirror_configuration",
            side_effect=fake_mirror_configuration,
        )
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged",
            return_value=(1, b"", b"no such provider"),
        )

        with pytest.raises(TFWorkerException, match="Unable to mirror providers"):
            tf_util.mirror_providers(
                "providers", "/bin/terraform", "/working", "/cache"
            )

    def test_mirror_skips_when_all_cached(self, mocker):
        """An IndexError from the config writer means nothing needs mirroring."""
        mocker.patch.object(
            tf_util.tfhelpers, "_write_mirror_configuration", side_effect=IndexError
        )
        run = mocker.patch("tfworker.util.terraform.pipe_exec_logged")

        tf_util.mirror_providers("providers", "/bin/terraform", "/working", "/cache")

        run.assert_not_called()


@pytest.fixture
def pinned_providers():
    providers = ProvidersCollection(
        providers_odict={
            "aws": {"requirements": {"version": "5.1.0"}},
            "kubectl": {
                "requirements": {"source": "gavinbunney/kubectl", "version": "1.14.0"}
            },
        },
        authenticators=MagicMock(),
    )
    yield providers
    ProvidersCollection.delete_instance()


def _package(cache, hostname, namespace, ptype, version):
    opsys, arch = get_platform()
    directory = cache / hostname / namespace / ptype
    directory.mkdir(parents=True, exist_ok=True)
    package = directory / f"terraform-provider-{ptype}_{version}_{opsys}_{arch}.zip"
    package.write_text(f"{ptype} {version}")
    return package


class TestLinkPinnedProviders:
    def test_links_only_the_pinned_versions(self, tmp_path, pinned_providers):
        cache = tmp_path / "cache"
        aws = _package(cache, "registry.terraform.io", "hashicorp", "aws", "5.1.0")
        _package(cache, "registry.terraform.io", "hashicorp", "aws", "5.2.0")
        kubectl = _package(
            cache, "registry.terraform.io", "gavinbunney", "kubectl", "1.14.0"
        )
        mirror = tmp_path / "pinned"

        tf_util.link_pinned_providers(pinned_providers, str(cache), str(mirror))

        links = sorted(p for p in mirror.rglob("*.zip"))
        assert [p.name for p in links] == [kubectl.name, aws.name]
        assert all(p.is_symlink() for p in links)
        assert {p.resolve() for p in links} == {aws.resolve(), kubectl.resolve()}
        assert (
            links[0].parent
            == mirror / "registry.terraform.io" / "gavinbunney" / "kubectl"
        )

    def test_rebuilds_an_existing_mirror(self, tmp_path, pinned_providers):
        cache = tmp_path / "cache"
        _package(cache, "registry.terraform.io", "hashicorp", "aws", "5.1.0")
        _package(cache, "registry.terraform.io", "gavinbunney", "kubectl", "1.14.0")
        mirror = tmp_path / "pinned"
        stale = _package(mirror, "registry.terraform.io", "hashicorp", "aws", "5.0.0")

        tf_util.link_pinned_providers(pinned_providers, str(cache), str(mirror))
        tf_util.link_pinned_providers(pinned_providers, str(cache), str(mirror))

        assert not stale.exists()
        assert len(list(mirror.rglob("*.zip"))) == 2

    def test_relative_cache_links_resolve(
        self, tmp_path, pinned_providers, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        _package(
            tmp_path / "cache", "registry.terraform.io", "hashicorp", "aws", "5.1.0"
        )
        _package(
            tmp_path / "cache",
            "registry.terraform.io",
            "gavinbunney",
            "kubectl",
            "1.14.0",
        )

        tf_util.link_pinned_providers(
            pinned_providers, "cache", str(tmp_path / "pinned")
        )

        assert all(p.exists() for p in (tmp_path / "pinned").rglob("*.zip"))

    def test_missing_package_raises(self, tmp_path, pinned_providers):
        cache = tmp_path / "cache"
        _package(cache, "registry.terraform.io", "hashicorp", "aws", "5.1.0")

        with pytest.raises(TFWorkerException, match="gavinbunney/kubectl 1.14.0"):
            tf_util.link_pinned_providers(
                pinned_providers, str(cache), str(tmp_path / "pinned")
            )

    def test_version_constraint_raises(self, tmp_path):
        providers = ProvidersCollection(
            providers_odict={"aws": {"requirements": {"version": ">= 5.0"}}},
            authenticators=MagicMock(),
        )
        try:
            with pytest.raises(TFWorkerException, match="single version"):
                tf_util.link_pinned_providers(
                    providers, str(tmp_path), str(tmp_path / "pinned")
                )
        finally:
            ProvidersCollection.delete_instance()


class TestLockProviders:
    def test_plugin_cache_flag_is_optional(self, tmp_path, mocker):
        run = mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged", return_value=(0, b"", b"")
        )
        opsys, arch = get_platform()

        tf_util.lock_providers("/bin/terraform", str(tmp_path), "/pinned", {}, "def1")

        assert run.call_args.args[0] == (
            f"/bin/terraform providers lock -fs-mirror=/pinned -platform={opsys}_{arch}"
        )

    def test_runs_providers_lock_against_the_mirror(self, tmp_path, mocker):
        run = mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged", return_value=(0, b"", b"")
        )
        opsys, arch = get_platform()

        tf_util.lock_providers(
            "/bin/terraform",
            str(tmp_path),
            "/pinned",
            {"ENV": "1"},
            "def1",
            plugin_cache=True,
        )

        assert run.call_args.args[0] == (
            "/bin/terraform providers lock -enable-plugin-cache "
            f"-fs-mirror=/pinned -platform={opsys}_{arch}"
        )
        kwargs = run.call_args.kwargs
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"] == {"ENV": "1"}
        assert kwargs["label"] == "terraform providers lock"
        assert kwargs["extra"]["definition"] == "def1"

    def test_replaces_an_existing_lockfile(self, tmp_path, mocker):
        lockfile = tmp_path / TF_PROVIDER_DEFAULT_LOCKFILE
        lockfile.write_text("stale")
        seen = {}

        def fake_run(*args, **kwargs):
            seen["exists"] = lockfile.exists()
            return (0, b"", b"")

        mocker.patch("tfworker.util.terraform.pipe_exec_logged", side_effect=fake_run)

        tf_util.lock_providers("/bin/terraform", str(tmp_path), "/pinned", {}, "def1")

        assert seen["exists"] is False

    def test_failure_raises_with_terraform_error(self, tmp_path, mocker):
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged",
            return_value=(
                1,
                b"",
                b"\x1b[31mError:\x1b[0m provider hashicorp/null not found",
            ),
        )

        with pytest.raises(
            TFWorkerException,
            match="could not lock providers for definition def1; .*: Error: provider hashicorp/null not found",
        ):
            tf_util.lock_providers(
                "/bin/terraform", str(tmp_path), "/pinned", {}, "def1"
            )

    def test_failure_with_undecodable_stderr(self, tmp_path, mocker):
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged",
            return_value=(1, b"", b"Error: \xff bad"),
        )

        with pytest.raises(TFWorkerException, match="Error: \ufffd bad"):
            tf_util.lock_providers(
                "/bin/terraform", str(tmp_path), "/pinned", {}, "def1"
            )

    def test_failure_without_stderr(self, tmp_path, mocker):
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged", return_value=(1, b"", None)
        )

        with pytest.raises(TFWorkerException, match="could not lock providers"):
            tf_util.lock_providers(
                "/bin/terraform", str(tmp_path), "/pinned", {}, "def1"
            )


class TestFillPluginCache:
    def test_runs_one_init_requiring_the_pinned_providers(
        self, tmp_path, mocker, pinned_providers
    ):
        seen = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            seen["kwargs"] = kwargs
            seen["config"] = (Path(kwargs["cwd"]) / "terraform.tf").read_text()
            return (0, b"", b"")

        mocker.patch("tfworker.util.terraform.pipe_exec_logged", side_effect=fake_run)
        env = {
            "TF_PLUGIN_CACHE_DIR": "/plugins",
            "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE": "1",
        }

        tf_util.fill_plugin_cache(
            pinned_providers, "/bin/terraform", str(tmp_path), "/pinned", env
        )

        assert seen["command"] == (
            "/bin/terraform init -input=false -backend=false -plugin-dir=/pinned"
        )
        assert seen["kwargs"]["env"] == {"TF_PLUGIN_CACHE_DIR": "/plugins"}
        assert "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE" in env
        assert Path(seen["kwargs"]["cwd"]).parent == tmp_path
        assert seen["config"].startswith("terraform {\n  required_providers {")
        assert 'source = "hashicorp/aws"' in seen["config"]
        assert 'version = "5.1.0"' in seen["config"]
        assert 'source = "gavinbunney/kubectl"' in seen["config"]
        assert list(tmp_path.iterdir()) == []

    def test_failure_raises(self, tmp_path, mocker, pinned_providers):
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged",
            return_value=(1, b"", b"\x1b[31mError:\x1b[0m bad cache"),
        )

        with pytest.raises(
            TFWorkerException, match="could not fill the plugin cache: Error: bad cache"
        ):
            tf_util.fill_plugin_cache(
                pinned_providers, "/bin/terraform", str(tmp_path), "/pinned", {}
            )

    def test_failure_without_stderr(self, tmp_path, mocker, pinned_providers):
        mocker.patch(
            "tfworker.util.terraform.pipe_exec_logged", return_value=(1, b"", None)
        )

        with pytest.raises(TFWorkerException, match="could not fill the plugin cache"):
            tf_util.fill_plugin_cache(
                pinned_providers, "/bin/terraform", str(tmp_path), "/pinned", {}
            )

    def test_config_write_error_raises(self, tmp_path, mocker, pinned_providers):
        run = mocker.patch("tfworker.util.terraform.pipe_exec_logged")

        with pytest.raises(
            TFWorkerException, match="could not fill the plugin cache: .*No such file"
        ):
            tf_util.fill_plugin_cache(
                pinned_providers,
                "/bin/terraform",
                str(tmp_path / "missing"),
                "/pinned",
                {},
            )
        run.assert_not_called()
