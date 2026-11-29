import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import tfworker.util.log as log
from tfworker.util.system import pipe_exec
from tfworker.util.terraform_helpers import _load_tf_file

from .git_copier import GitCopier

MIN_GIT_VERSION = (2, 31)
_SCP_URL = re.compile(r"^(?P<user>[^@/:]+@)?(?P<host>[^/:]+):/?(?P<path>.+)$")


def mirror_env(definition_dir: str, env: Dict[str, str]) -> Dict[str, str]:
    """
    Return env with git pointed at local mirrors of the definition's git module sources.

    Each git module source in the definition's own .tf files gets one
    `git clone --mirror` per run, shared by every definition that uses it.
    git is pointed at the mirror with url.<mirror>.insteadOf entries added
    through GIT_CONFIG_COUNT after any already set. insteadOf matches by
    prefix, so only URLs ending in .git are mirrored, which keeps other
    repositories that share the prefix from being sent to the mirror. A
    source whose mirror can not be made is left out and fetched directly.

    Args:
        definition_dir (str): the prepared definition directory
        env (Dict[str, str]): the environment terraform get runs with

    Returns:
        Dict[str, str]: env, or a copy of it with the mirror entries added
    """
    urls = git_module_urls(definition_dir)
    if not urls or not _git_supports_config_env(env):
        return env
    try:
        start = count = int(env.get("GIT_CONFIG_COUNT") or "0")
    except ValueError:
        log.warn(
            f"GIT_CONFIG_COUNT={env['GIT_CONFIG_COUNT']} is not a number, fetching modules without a mirror"
        )
        return env

    mirrored = dict(env)
    for url in sorted(urls):
        mirror = _mirror(url, env)
        if mirror is None:
            continue
        for pattern in _url_patterns(url):
            mirrored[f"GIT_CONFIG_KEY_{count}"] = f"url.{mirror}.insteadOf"
            mirrored[f"GIT_CONFIG_VALUE_{count}"] = pattern
            count += 1
    if count == start:
        return env
    mirrored["GIT_CONFIG_COUNT"] = str(count)
    return mirrored


def git_module_urls(definition_dir: str) -> Set[str]:
    """Return the repository URLs ending in .git of the git:: module sources in a directory's .tf files"""
    urls = set()
    for path in sorted(Path(definition_dir).glob("*.tf")):
        try:
            parsed = _load_tf_file(str(path)) or {}
        except Exception as e:
            log.debug(f"not reading module sources from {path}: {e}")
            continue
        for block in parsed.get("module", []):
            for body in block.values():
                url = _repository_url(body.get("source"))
                if url and url.endswith(".git"):
                    urls.add(url)
    return urls


def _repository_url(source: object) -> Optional[str]:
    """_repository_url strips git::, the //subdir and the query from a git module source"""
    if not isinstance(source, str) or not source.startswith("git::"):
        return None
    url = source[len("git::") :].split("?", 1)[0]
    scheme = url.find("://")
    subdir = url.find("//", scheme + 3 if scheme != -1 else 0)
    if subdir != -1:
        url = url[:subdir]
    return url.rstrip("/") or None


def _url_patterns(url: str) -> List[str]:
    """_url_patterns returns the URL and, for scp-like URLs, the ssh:// form terraform hands git"""
    match = _SCP_URL.match(url) if "://" not in url else None
    if match is None:
        return [url]
    return [
        url,
        f"ssh://{match['user'] or ''}{match['host']}/{match['path'].lstrip('/')}",
    ]


def _mirror(url: str, env: Dict[str, str]) -> Optional[str]:
    """_mirror returns this run's mirror of url, making it on first use, or None if it can not"""

    def make() -> Optional[str]:
        path = None
        try:
            path = os.path.join(
                tempfile.mkdtemp(dir=GitCopier._cache_root()), "mirror.git"
            )
            exitcode, _, stderr = pipe_exec(
                f"git clone --quiet --mirror -- {shlex.quote(url)} {shlex.quote(path)}",
                env=env,
            )
        except OSError as e:
            exitcode, stderr = 1, str(e).encode()
        if exitcode != 0:
            if path is not None:
                shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            log.warn(
                f"unable to mirror module source {url}, terraform get will fetch it directly: {stderr.decode('utf-8', errors='replace').strip()}"
            )
            return None
        log.debug(f"mirrored module source {url} to {path}")
        return path

    return GitCopier._clones.get(("module-mirror", url), make)


def _git_supports_config_env(env: Dict[str, str]) -> bool:
    """_git_supports_config_env reports whether git reads GIT_CONFIG_COUNT, warning once when not"""

    def check() -> bool:
        version = _git_version(env)
        if version is not None and version >= MIN_GIT_VERSION:
            return True
        found = ".".join(map(str, version)) if version else "unknown"
        log.warn(
            f"module_mirror needs git {'.'.join(map(str, MIN_GIT_VERSION))} or newer (found {found}), fetching modules directly"
        )
        return False

    return GitCopier._clones.get(("module-mirror-git-version",), check)


def _git_version(env: Dict[str, str]) -> Optional[Tuple[int, int]]:
    """_git_version returns git's (major, minor) version, or None when it can not be read"""
    try:
        exitcode, stdout, _ = pipe_exec("git --version", env=env)
    except OSError:
        return None
    match = re.search(rb"(\d+)\.(\d+)", stdout or b"")
    if exitcode != 0 or match is None:
        return None
    return int(match[1]), int(match[2])
