import os
import shutil
import subprocess
import threading
from unittest import mock

import pytest

from tfworker.copier import GitCopier, module_mirror
from tfworker.copier.module_mirror import git_module_urls, mirror_env


@pytest.fixture
def git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in list(os.environ):
        if k.startswith("GIT_CONFIG_") and k not in (
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_NOSYSTEM",
        ):
            monkeypatch.delenv(k)
    return dict(os.environ)


@pytest.fixture
def upstream(tmp_path, git_env):
    repo = tmp_path / "upstream.git"
    (repo / "vpc").mkdir(parents=True)
    (repo / "vpc" / "main.tf").write_text("# vpc")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    return repo


def _definition(path, *sources):
    path.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f'module "m{n}" {{\n  source = "{s}"\n}}\n' for n, s in enumerate(sources)
    )
    (path / "main.tf").write_text(body)
    return path


class TestGitModuleUrls:
    def test_finds_git_sources(self, tmp_path):
        d = _definition(
            tmp_path / "def",
            "git::https://example.com/org/vpc.git//modules/a?ref=v1.2.0",
            "git::https://example.com/org/vpc.git?ref=v2",
            "git::ssh://git@example.com/org/db.git",
            "git::git@example.com:org/dns.git//sub",
            "git::https://example.com/org/no-suffix",
            "./local",
            "hashicorp/consul/aws",
        )
        (d / "broken.tf").write_text("module {{{")
        (d / "chars.tf").write_text("@@@ \x00")
        (d / "binary.tf").write_bytes(b"\xff\xfe")
        (d / "nested").mkdir()
        (d / "nested" / "x.tf").write_text(
            'module "n" {\n  source = "git::https://example.com/nested.git"\n}\n'
        )

        assert git_module_urls(str(d)) == {
            "https://example.com/org/vpc.git",
            "ssh://git@example.com/org/db.git",
            "git@example.com:org/dns.git",
        }

    def test_url_patterns(self):
        assert module_mirror._url_patterns("https://example.com/x.git") == [
            "https://example.com/x.git"
        ]
        assert module_mirror._url_patterns("git@example.com:org/x.git") == [
            "git@example.com:org/x.git",
            "ssh://git@example.com/org/x.git",
        ]
        assert module_mirror._url_patterns("git@example.com:/abs/x.git") == [
            "git@example.com:/abs/x.git",
            "ssh://git@example.com/abs/x.git",
        ]

    @pytest.mark.parametrize(
        "source,url",
        [
            (
                "git::ssh://git@example.com:2222/org/x.git//sub?ref=v1",
                "ssh://git@example.com:2222/org/x.git",
            ),
            (
                "git::https://example.com/x.git?depth=1&ref=main",
                "https://example.com/x.git",
            ),
            ("git::https://example.com/x.git/", "https://example.com/x.git"),
        ],
    )
    def test_repository_url(self, source, url):
        assert module_mirror._repository_url(source) == url

    def test_repository_url_rejects_non_git(self):
        assert module_mirror._repository_url(None) is None
        assert module_mirror._repository_url("git::") is None


class TestMirrorEnv:
    def test_terraform_style_clone_uses_the_mirror(self, tmp_path, upstream, git_env):
        url = upstream.as_uri()
        d = _definition(tmp_path / "def", f"git::{url}//vpc?ref=master")
        env = {
            **git_env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.quotepath",
            "GIT_CONFIG_VALUE_0": "false",
        }

        mirrored = mirror_env(str(d), env)

        assert env["GIT_CONFIG_COUNT"] == "1"
        assert mirrored["GIT_CONFIG_COUNT"] == "2"
        assert mirrored["GIT_CONFIG_KEY_0"] == "core.quotepath"
        mirror = mirrored["GIT_CONFIG_KEY_1"][len("url.") : -len(".insteadOf")]
        assert mirrored["GIT_CONFIG_KEY_1"] == f"url.{mirror}.insteadOf"
        assert mirrored["GIT_CONFIG_VALUE_1"] == url
        assert os.path.isfile(os.path.join(mirror, "HEAD"))

        shutil.rmtree(upstream)
        subprocess.run(
            ["git", "clone", "-q", url, str(tmp_path / "module")],
            env=mirrored,
            check=True,
        )
        assert (tmp_path / "module" / "vpc" / "main.tf").read_text() == "# vpc"

    def test_one_mirror_per_url_per_run(self, tmp_path, upstream, git_env):
        url = upstream.as_uri()
        a = _definition(tmp_path / "a", f"git::{url}//vpc")
        b = _definition(tmp_path / "b", f"git::{url}?ref=master")
        with mock.patch(
            "tfworker.copier.module_mirror.pipe_exec", wraps=module_mirror.pipe_exec
        ) as pe:
            first = mirror_env(str(a), git_env)
            second = mirror_env(str(b), git_env)
        clones = [c for c in pe.call_args_list if "--mirror" in c.args[0]]
        assert len(clones) == 1
        assert first["GIT_CONFIG_KEY_0"] == second["GIT_CONFIG_KEY_0"]

    def test_failed_mirror_falls_back(self, tmp_path, git_env):
        d = _definition(tmp_path / "def", f"git::file://{tmp_path}/missing.git")
        with mock.patch("tfworker.copier.module_mirror.log.warn") as warn:
            assert mirror_env(str(d), git_env) is git_env
            assert mirror_env(str(d), git_env) is git_env
        assert warn.call_count == 1
        assert "fetch it directly" in warn.call_args.args[0]
        assert list(os.scandir(GitCopier._cache_root())) == []

    def test_git_missing_falls_back(self, tmp_path, git_env):
        d = _definition(tmp_path / "def", "git::https://example.com/x.git")
        with mock.patch(
            "tfworker.copier.module_mirror.pipe_exec",
            side_effect=[(0, b"git version 2.43.0", b""), FileNotFoundError("git")],
        ):
            assert mirror_env(str(d), git_env) is git_env

    def test_cache_dir_error_falls_back(self, tmp_path, git_env):
        d = _definition(tmp_path / "def", "git::https://example.com/x.git")
        with (
            mock.patch(
                "tfworker.copier.module_mirror.pipe_exec",
                return_value=(0, b"git version 2.43.0", b""),
            ),
            mock.patch(
                "tfworker.copier.module_mirror.tempfile.mkdtemp",
                side_effect=OSError("no space left on device"),
            ),
        ):
            assert mirror_env(str(d), git_env) is git_env

    def test_cache_path_with_space(self, tmp_path, upstream, git_env):
        GitCopier.configure_cache(tmp_path / "has space")
        d = _definition(tmp_path / "def", f"git::{upstream.as_uri()}")
        mirrored = mirror_env(str(d), git_env)
        assert " " in mirrored["GIT_CONFIG_KEY_0"]
        subprocess.run(
            ["git", "clone", "-q", upstream.as_uri(), str(tmp_path / "module")],
            env=mirrored,
            check=True,
        )

    def test_url_without_git_suffix_is_not_mirrored(self, tmp_path, git_env):
        """insteadOf is a prefix match; .../mod would also catch .../mod-extra"""
        d = _definition(tmp_path / "def", "git::https://example.com/org/mod")
        with mock.patch("tfworker.copier.module_mirror.pipe_exec") as pe:
            assert mirror_env(str(d), git_env) is git_env
        pe.assert_not_called()

    def test_concurrent_definitions_share_one_mirror(self, tmp_path, upstream, git_env):
        url = upstream.as_uri()
        defs = [_definition(tmp_path / f"d{n}", f"git::{url}") for n in range(6)]
        started = threading.Barrier(len(defs))
        results = []

        def run(d):
            started.wait()
            results.append(mirror_env(str(d), git_env))

        with mock.patch(
            "tfworker.copier.module_mirror.pipe_exec", wraps=module_mirror.pipe_exec
        ) as pe:
            threads = [threading.Thread(target=run, args=(d,)) for d in defs]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert len([c for c in pe.call_args_list if "--mirror" in c.args[0]]) == 1
        assert len({r["GIT_CONFIG_KEY_0"] for r in results}) == 1

    def test_empty_git_config_count(self, tmp_path, upstream, git_env):
        d = _definition(tmp_path / "def", f"git::{upstream.as_uri()}")
        mirrored = mirror_env(str(d), {**git_env, "GIT_CONFIG_COUNT": ""})
        assert mirrored["GIT_CONFIG_COUNT"] == "1"

    def test_no_git_sources_leaves_env(self, tmp_path, git_env):
        d = _definition(tmp_path / "def", "./local")
        assert mirror_env(str(d), git_env) is git_env

    @pytest.mark.parametrize(
        "result",
        [
            (0, b"git version 2.30.9", b""),
            (1, b"", b""),
            FileNotFoundError("git"),
        ],
    )
    def test_old_or_missing_git_leaves_env(self, tmp_path, git_env, result):
        d = _definition(tmp_path / "def", "git::https://example.com/x.git")
        side_effect = result if isinstance(result, Exception) else [result]
        with (
            mock.patch(
                "tfworker.copier.module_mirror.pipe_exec", side_effect=side_effect
            ) as pe,
            mock.patch("tfworker.copier.module_mirror.log.warn") as warn,
        ):
            assert mirror_env(str(d), git_env) is git_env
            assert mirror_env(str(d), git_env) is git_env
        assert pe.call_count == 1
        assert warn.call_count == 1
        assert "git 2.31 or newer" in warn.call_args.args[0]

    def test_bad_git_config_count_leaves_env(self, tmp_path, git_env):
        d = _definition(tmp_path / "def", "git::https://example.com/x.git")
        env = {**git_env, "GIT_CONFIG_COUNT": "two"}
        with mock.patch(
            "tfworker.copier.module_mirror.pipe_exec",
            return_value=(0, b"git version 2.43.0", b""),
        ):
            assert mirror_env(str(d), env) is env
