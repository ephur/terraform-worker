import atexit
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple, Union

from tfworker.util.system import pipe_exec

from .factory import Copier
from .once import KeyedOnce


class GitCopier(Copier):
    _register_name = "git"
    _remotes = KeyedOnce()
    _clones = KeyedOnce()
    _cache_guard = threading.Lock()
    _cache_parent: Union[str, Path, None] = None
    _cache_dir: Optional[str] = None

    def copy(self, **kwargs) -> None:
        """copy clones a remote git repo, and puts the requested files into the destination"""
        dest = self.get_destination(**kwargs)
        branch = "master"
        git_cmd = "git"
        git_args = ""
        reset_repo = False

        sub_path = ""
        if "sub_path" in kwargs and kwargs["sub_path"]:
            sub_path = kwargs["sub_path"].strip("/")

        if "branch" in kwargs and kwargs["branch"]:
            branch = kwargs["branch"]
        if "git_cmd" in kwargs and kwargs["git_cmd"]:
            git_cmd = kwargs["git_cmd"]
        if "git_args" in kwargs and kwargs["git_args"]:
            git_args = kwargs["git_args"]
        if "reset_repo" in kwargs and kwargs["reset_repo"]:
            reset_repo = kwargs["reset_repo"]

        # .git reaches the definition only when the repository root is copied
        # without reset_repo, and hooks there may read its history
        shallow = os.path.normpath(sub_path or ".") != "." or bool(reset_repo)
        clone = self._clone(git_cmd, git_args, branch, shallow)
        source_path = f"{clone}/{sub_path}"
        self.check_conflicts(source_path)
        shutil.copytree(
            source_path,
            dest,
            dirs_exist_ok=True,
            ignore=_skip_repo_files(source_path) if reset_repo else None,
        )

    def _clone(self, git_cmd: str, git_args: str, branch: str, shallow: bool) -> str:
        """_clone returns this run's clone of the source branch, cloning it on first use"""
        key = (self._source, branch, git_cmd, git_args, shallow)
        path, error = GitCopier._clones.get(key, lambda: GitCopier._make_clone(*key))
        if error is not None:
            raise RuntimeError(error)
        return path

    @classmethod
    def _make_clone(
        cls, source: str, branch: str, git_cmd: str, git_args: str, shallow: bool
    ) -> Tuple[Optional[str], Optional[str]]:
        """_make_clone clones source into the cache, returning its path or the clone error"""
        path = tempfile.mkdtemp(dir=cls._cache_root())
        try:
            exitcode, _, stderr = pipe_exec(
                re.sub(
                    r"\s+",
                    " ",
                    f"{git_cmd} {git_args} clone {source} --branch {branch} --single-branch {'--depth 1 ' if shallow else ''}./",
                ),
                cwd=path,
            )
        except Exception:
            shutil.rmtree(path, ignore_errors=True)
            raise
        if exitcode != 0:
            shutil.rmtree(path, ignore_errors=True)
            if shallow:
                return cls._make_clone(source, branch, git_cmd, git_args, False)
            return None, f"unable to clone {source}, {stderr.decode('utf-8')}"
        return path, None

    @classmethod
    def configure_cache(cls, parent: Union[str, Path, None]) -> None:
        """configure_cache starts a new clone cache under parent, removing the previous one"""
        with cls._cache_guard:
            if cls._cache_dir is not None:
                shutil.rmtree(cls._cache_dir, ignore_errors=True)
            cls._clones.clear()
            cls._cache_parent = parent
            cls._cache_dir = None

    @classmethod
    def _cache_root(cls) -> str:
        """_cache_root returns the clone cache directory, removed when the process exits"""
        with cls._cache_guard:
            if cls._cache_dir is None:
                if cls._cache_parent is not None:
                    Path(cls._cache_parent).mkdir(parents=True, exist_ok=True)
                cls._cache_dir = tempfile.mkdtemp(
                    prefix="tfworker-git-", dir=cls._cache_parent
                )
                atexit.register(shutil.rmtree, cls._cache_dir, ignore_errors=True)
            return cls._cache_dir

    @staticmethod
    def type_match(source: str, **kwargs) -> bool:
        # if the remote is a local file, then it's not a git repo
        if os.path.exists(source):
            return False

        """type matches uses git to see if the source is a valid git remote"""
        git_cmd = "git"
        git_args = ""

        if "git_cmd" in kwargs:
            git_cmd = kwargs["git_cmd"]
        if "git_args" in kwargs:
            git_args = kwargs["git_args"]

        return GitCopier._remotes.get(
            (git_cmd, git_args, source),
            lambda: GitCopier._ls_remote(git_cmd, git_args, source),
        )

    @staticmethod
    def _ls_remote(git_cmd: str, git_args: str, source: str) -> bool:
        """_ls_remote reports whether git can reach source as a remote"""
        try:
            return_code, _, _ = pipe_exec(f"{git_cmd} {git_args} ls-remote {source}")
        except (PermissionError, FileNotFoundError):
            return False
        return return_code == 0


def _skip_repo_files(root: str) -> Callable[[str, List[str]], Set[str]]:
    """_skip_repo_files returns a copytree ignore that leaves out git and github files at root"""

    def ignore(directory: str, names: List[str]) -> Set[str]:
        if os.path.normpath(directory) != os.path.normpath(root):
            return set()
        return {".git", ".github"}.intersection(names)

    return ignore
