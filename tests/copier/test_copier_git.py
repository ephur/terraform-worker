import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Tuple
from unittest import mock

import pytest

from tfworker.copier import GitCopier

C_CONFLICTS = ["test.txt", "foo", "test.tf"]
C_SOURCE = "test_source"
if platform.system() == "Darwin":
    C_ROOT_PATH = "/private/tmp/test"
else:
    C_ROOT_PATH = "/tmp/test/"


def mock_pipe_exec_type_match(cmd: str) -> Tuple[int, str, str]:
    """a mock function to return specific results based on supplied command"""
    tokens = " ".join(cmd.split()).split(" ")
    if tokens[1] == "ls-remote":
        if tokens[2] == "permissionerror":
            raise PermissionError
        if tokens[2] == "filenotfounderror":
            raise FileNotFoundError
        if tokens[2] == "validremote":
            return (0, "", "")
    if tokens[0] == "/opt/bin/git":
        return (0, "", "")
    else:
        raise NotImplementedError("bad use of mock")


def mock_pipe_exec_clone(cmd: str, cwd: str) -> Tuple[int, str, str]:
    """a mock function to copy files and imitate a git clone"""
    tokens = re.split(r"\s+", cmd)
    assert os.path.isdir(tokens[2])
    shutil.copytree(tokens[2], cwd, dirs_exist_ok=True)
    return (0, "", "")


class TestGitCopier:
    """test the GitCopier copier"""

    def test_copy(self, request, tmp_path):
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=mock_pipe_exec_clone
        ) as mocked:
            """test a failing condition, conflicting files, no branch so check clone called with master"""
            dpath = f"{str(tmp_path)}/destination"
            spath = f"{request.config.rootdir}/tests/fixtures/definitions/test_a"
            c = GitCopier(source=spath, destination=dpath, conflicts=C_CONFLICTS)
            with pytest.raises(FileExistsError):
                c.copy()

            assert (
                mocked.call_args.args[0]
                == f"git clone {spath} --branch master --single-branch ./"
            )

            """ test a succeeding condition, extra options passed """
            spath = f"{request.config.rootdir}/tests/fixtures/definitions"
            c = GitCopier(source=spath, destination=dpath, conflicts=[])
            c.copy(
                branch="foo",
                sub_path="test_a",
                git_cmd="git",
                git_args="",
                reset_repo=True,
            )
            assert (
                mocked.call_args.args[0]
                == f"git clone {spath} --branch foo --single-branch --depth 1 ./"
            )
            assert os.path.isfile(f"{dpath}/test.tf")

    def test_type_match(self):
        """tests to ensure the various git cases return properly"""
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec",
            side_effect=mock_pipe_exec_type_match,
        ) as mocked:
            result = GitCopier.type_match("permissionerror")
            assert result is False
            mocked.assert_called_with("git  ls-remote permissionerror")

            result = GitCopier.type_match("filenotfounderror")
            assert result is False
            mocked.assert_called_with("git  ls-remote filenotfounderror")

            result = GitCopier.type_match(
                "string_inspect", git_cmd="/opt/bin/git", git_args="--bar"
            )
            assert result is True
            mocked.assert_called_with("/opt/bin/git --bar ls-remote string_inspect")

    def test_type_match_remembers_remotes(self):
        """ls-remote runs once per source, reachable or not"""
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec",
            side_effect=mock_pipe_exec_type_match,
        ) as mocked:
            assert GitCopier.type_match("validremote") is True
            assert GitCopier.type_match("validremote") is True
            assert mocked.call_count == 1

            assert GitCopier.type_match("validremote", git_cmd="/opt/bin/git") is True
            assert mocked.call_count == 2

            assert GitCopier.type_match("permissionerror") is False
            assert GitCopier.type_match("permissionerror") is False
            assert mocked.call_count == 3

    def test_type_match_concurrent_callers_share_one_probe(self):
        started = threading.Barrier(8)

        def slow_ls_remote(cmd):
            time.sleep(0.05)
            return (0, b"", b"")

        results = []

        def probe():
            started.wait()
            results.append(GitCopier.type_match("sharedremote"))

        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=slow_ls_remote
        ) as mocked:
            threads = [threading.Thread(target=probe) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert mocked.call_count == 1
        assert results == [True] * 8

    def test_type_match_nonzero_exit(self):
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", return_value=(128, b"", b"")
        ):
            assert GitCopier.type_match("missingremote") is False

    def test_copy_shares_one_clone(self, tmp_path):
        """definitions on the same source and branch copy out of one clone"""
        source = _make_repo(tmp_path / "repo")
        GitCopier.configure_cache(tmp_path / "work")
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=mock_pipe_exec_clone
        ) as mocked:
            GitCopier(str(source), destination=str(tmp_path / "a")).copy(sub_path="a")
            GitCopier(str(source), destination=str(tmp_path / "b")).copy(sub_path="/b/")
            GitCopier(str(source), destination=str(tmp_path / "c")).copy(branch="dev")

        assert mocked.call_count == 2
        assert (tmp_path / "a" / "a.tf").is_file()
        assert (tmp_path / "b" / "b.tf").is_file()
        assert (tmp_path / "c" / ".git" / "HEAD").is_file()
        clones = list((tmp_path / "work").glob("tfworker-git-*/*"))
        assert len(clones) == 2

    def test_copy_reset_repo_leaves_clone_intact(self, tmp_path):
        source = _make_repo(tmp_path / "repo")
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=mock_pipe_exec_clone
        ):
            GitCopier(str(source), destination=str(tmp_path / "reset")).copy(
                reset_repo=True
            )
            GitCopier(str(source), destination=str(tmp_path / "kept")).copy()
            GitCopier(str(source), destination=str(tmp_path / "sub")).copy(
                sub_path="a", reset_repo=True
            )

        assert not (tmp_path / "reset" / ".git").exists()
        assert not (tmp_path / "reset" / ".github").exists()
        assert (tmp_path / "reset" / "a" / ".github" / "keep").is_file()
        assert (tmp_path / "kept" / ".git" / "HEAD").is_file()
        assert (tmp_path / "kept" / ".github" / "workflow.yml").is_file()
        assert not (tmp_path / "sub" / ".github").exists()
        assert (tmp_path / "sub" / "a.tf").is_file()
        clones = list(Path(GitCopier._cache_root()).iterdir())
        assert len(clones) == 2
        for clone in clones:
            assert (clone / ".git" / "HEAD").is_file()
            assert (clone / ".github" / "workflow.yml").is_file()
            assert (clone / "a" / ".github" / "keep").is_file()

    def test_clone_key_includes_git_cmd_and_args(self, tmp_path):
        source = _make_repo(tmp_path / "repo")

        def clone(cmd, cwd):
            return mock_pipe_exec_clone(re.sub(r"^\S+ (-c \S+ )?", "git ", cmd), cwd)

        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=clone
        ) as mocked:
            for n, opts in enumerate(
                [{}, {}, {"git_cmd": "/usr/bin/git"}, {"git_args": "-c a=b"}]
            ):
                GitCopier(str(source), destination=str(tmp_path / f"d{n}")).copy(**opts)
        assert mocked.call_count == 3

    def test_clone_exception_removes_its_directory(self, tmp_path):
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=FileNotFoundError
        ):
            with pytest.raises(FileNotFoundError):
                GitCopier("src", destination=str(tmp_path / "d")).copy()
        assert list(Path(GitCopier._cache_root()).iterdir()) == []

    def test_copy_conflicts_checked_per_copy(self, tmp_path):
        source = _make_repo(tmp_path / "repo")
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=mock_pipe_exec_clone
        ):
            GitCopier(str(source), destination=str(tmp_path / "ok")).copy(sub_path="a")
            with pytest.raises(FileExistsError):
                GitCopier(
                    str(source), destination=str(tmp_path / "bad"), conflicts=["b.tf"]
                ).copy(sub_path="b")

    def test_failed_clone_fails_every_copy(self, tmp_path):
        GitCopier.configure_cache(tmp_path / "work")
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec",
            return_value=(128, b"", b"fatal: not found"),
        ) as mocked:
            for dest in ("a", "b"):
                with pytest.raises(RuntimeError, match="unable to clone src, fatal"):
                    GitCopier("src", destination=str(tmp_path / dest)).copy()
        assert mocked.call_count == 1
        assert list((tmp_path / "work").glob("tfworker-git-*/*")) == []

    def test_concurrent_copies_share_one_clone(self, tmp_path):
        source = _make_repo(tmp_path / "repo")
        started = threading.Barrier(8)
        errors = []

        def slow_clone(cmd, cwd):
            time.sleep(0.05)
            return mock_pipe_exec_clone(cmd, cwd)

        def copy(n):
            started.wait()
            try:
                GitCopier(str(source), destination=str(tmp_path / f"d{n}")).copy(
                    sub_path="a"
                )
            except Exception as e:  # pragma: no cover
                errors.append(e)

        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=slow_clone
        ) as mocked:
            threads = [threading.Thread(target=copy, args=(n,)) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert errors == []
        assert mocked.call_count == 1
        for n in range(8):
            assert (tmp_path / f"d{n}" / "a.tf").is_file()

    def test_shallow_unless_git_reaches_the_definition(self, tmp_path):
        source = _make_repo(tmp_path / "repo")
        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=mock_pipe_exec_clone
        ) as mocked:
            GitCopier(str(source), destination=str(tmp_path / "a")).copy(sub_path="a")
            GitCopier(str(source), destination=str(tmp_path / "r")).copy(
                reset_repo=True
            )
            GitCopier(str(source), destination=str(tmp_path / "root")).copy()
            for n, sub_path in enumerate([".", "./", "a/.."]):
                GitCopier(str(source), destination=str(tmp_path / f"dot{n}")).copy(
                    sub_path=sub_path
                )

        commands = [c.args[0] for c in mocked.call_args_list]
        assert commands == [
            f"git clone {source} --branch master --single-branch --depth 1 ./",
            f"git clone {source} --branch master --single-branch ./",
        ]

    def test_shallow_clone_failure_retries_full(self, tmp_path):
        source = _make_repo(tmp_path / "repo")

        def no_shallow(cmd, cwd):
            if "--depth" in cmd:
                return (128, b"", b"dumb http transport does not support shallow")
            return mock_pipe_exec_clone(cmd, cwd)

        with mock.patch(
            "tfworker.copier.git_copier.pipe_exec", side_effect=no_shallow
        ) as mocked:
            GitCopier(str(source), destination=str(tmp_path / "a")).copy(sub_path="a")
            GitCopier(str(source), destination=str(tmp_path / "b")).copy(sub_path="b")

        assert mocked.call_count == 2
        assert (tmp_path / "b" / "b.tf").is_file()

    def test_real_git_clones(self, tmp_path, monkeypatch):
        """a shallow clone for a sub_path, the full history when .git is copied"""
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        repo = tmp_path / "upstream"
        (repo / "mod").mkdir(parents=True)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["checkout", "-q", "-b", "master"], check=True)
        for n in range(2):
            (repo / "mod" / "main.tf").write_text(f"# {n}")
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-q", "-m", str(n)], check=True)
            subprocess.run(git + ["tag", "-a", f"v{n}", "-m", str(n)], check=True)
        url = f"file://{repo}"

        GitCopier(url, destination=str(tmp_path / "tag")).copy(
            branch="v0", sub_path="mod"
        )
        assert (tmp_path / "tag" / "main.tf").read_text() == "# 0"

        GitCopier(url, destination=str(tmp_path / "sub")).copy(sub_path="mod")
        GitCopier(url, destination=str(tmp_path / "root")).copy()

        assert (tmp_path / "sub" / "main.tf").read_text() == "# 1"
        assert not (tmp_path / "sub" / ".git").exists()
        log = subprocess.run(
            ["git", "-C", str(tmp_path / "root"), "rev-list", "--count", "HEAD"],
            capture_output=True,
            check=True,
        )
        assert log.stdout.strip() == b"2"
        shallow = list(Path(GitCopier._cache_root()).glob("*/.git/shallow"))
        assert len(shallow) == 2

    def test_configure_cache(self, tmp_path):
        parent = tmp_path / "not" / "yet"
        GitCopier.configure_cache(parent)
        assert not parent.exists()
        root = GitCopier._cache_root()
        assert os.path.dirname(root) == str(parent)
        assert GitCopier._cache_root() == root

        GitCopier.configure_cache(parent)
        assert not os.path.exists(root)
        assert GitCopier._cache_root() != root


def _make_repo(path):
    """make a directory laid out like a clone, with git and github files at the root"""
    for f in (
        ".git/HEAD",
        ".github/workflow.yml",
        "a/a.tf",
        "a/.github/keep",
        "b/b.tf",
    ):
        (path / f).parent.mkdir(parents=True, exist_ok=True)
        (path / f).write_text(f)
    return path
