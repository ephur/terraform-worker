"""Decide which released images to rebuild for a newer base image.

Reads OWNER, COMPONENT (worker, console or all), VERSION (one release to
rebuild, optional) and FORCE ("true" rebuilds even when the base is
unchanged) from the environment, and writes a JSON list of builds as
`matrix=` to $GITHUB_OUTPUT (and stdout).

Without VERSION, the candidates are the newest final release of each of the
two newest minor lines. A candidate is rebuilt when the base image its
Dockerfile names now points at a different digest than the one recorded in
the released image's labels. Each rebuild is the next revision,
<version>-r<N+1>, and moves <version>, plus <major>.<minor> and <major> when
the release is the newest final in those lines.
"""

import json
import os
import re
import subprocess
import sys

COMPONENTS = {
    "worker": {
        "prefix": "v",
        "image": "terraform-worker",
        "dockerfile": "Dockerfile",
    },
    "console": {
        "prefix": "console-v",
        "image": "tfworker-console",
        "dockerfile": "console/Dockerfile",
    },
}
FINAL = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
LINES = 2


def run(*cmd: str) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def final_releases(prefix: str) -> list[tuple[int, int, int]]:
    versions = []
    for tag in run("git", "tag", "--list", f"{prefix}[0-9]*").split():
        m = FINAL.match(tag[len(prefix) :])
        if m:
            versions.append(tuple(int(x) for x in m.groups()))
    return sorted(versions)


def candidates(versions: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    newest: dict[tuple[int, int], tuple[int, int, int]] = {}
    for v in versions:
        newest[v[:2]] = v
    return [newest[line] for line in sorted(newest)[-LINES:]]


def base_name(tag: str, dockerfile: str) -> str:
    text = run("git", "show", f"{tag}:{dockerfile}")
    m = re.search(r"^ARG PYTHON_VERSION=(\S+)$", text, re.MULTILINE)
    if not m:
        raise SystemExit(f"::error::no ARG PYTHON_VERSION in {tag}:{dockerfile}")
    return f"python:{m.group(1)}-slim"


def manifest_digest(ref: str) -> str:
    out = run(
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        ref,
        "--format",
        "{{json .Manifest}}",
    )
    return json.loads(out)["digest"]


def image_labels(ref: str) -> dict[str, str] | None:
    try:
        out = run(
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            ref,
            "--format",
            "{{json .Image}}",
        )
    except subprocess.CalledProcessError:
        return None
    image = json.loads(out)
    # a multi-platform image is keyed by platform; every platform has the
    # same labels
    if "config" not in image:
        image = next(iter(image.values()))
    return image.get("config", {}).get("Labels") or {}


def revisions(repo: str, version: str) -> list[int]:
    try:
        tags = json.loads(run("skopeo", "list-tags", f"docker://{repo}"))["Tags"]
    except subprocess.CalledProcessError:
        return []
    pattern = re.compile(rf"^{re.escape(version)}-r(\d+)$")
    return [int(m.group(1)) for t in tags if (m := pattern.match(t))]


def rolling_tags(version: tuple[int, int, int], versions: list) -> list[str]:
    tags = [".".join(map(str, version))]
    if version == max(v for v in versions if v[:2] == version[:2]):
        tags.append(f"{version[0]}.{version[1]}")
    if version == max(v for v in versions if v[0] == version[0]):
        tags.append(str(version[0]))
    return tags


def main() -> int:
    owner = os.environ["OWNER"]
    component = os.environ.get("COMPONENT") or "all"
    wanted = os.environ.get("VERSION", "")
    force = os.environ.get("FORCE") == "true"
    names = list(COMPONENTS) if component == "all" else [component]
    digests: dict[str, str] = {}
    builds = []
    for name in names:
        conf = COMPONENTS[name]
        versions = final_releases(conf["prefix"])
        if wanted:
            m = FINAL.match(wanted)
            if not m or tuple(int(x) for x in m.groups()) not in versions:
                print(f"::error::{conf['prefix']}{wanted} is not a final release")
                return 1
            chosen = [tuple(int(x) for x in m.groups())]
        else:
            chosen = candidates(versions)
        repo = f"ghcr.io/{owner}/{conf['image']}"
        for v in chosen:
            version = ".".join(map(str, v))
            tag = f"{conf['prefix']}{version}"
            labels = image_labels(f"{repo}:{version}")
            if labels is None:
                print(f"::warning::{repo}:{version} was never published; skipped")
                continue
            base = base_name(tag, conf["dockerfile"])
            if base not in digests:
                digests[base] = manifest_digest(base)
            digest = digests[base]
            recorded = labels.get("org.opencontainers.image.base.digest", "")
            if recorded == digest and not force:
                print(f"{repo}:{version} is on the current {base}")
                continue
            revision = max(revisions(repo, version), default=1) + 1
            builds.append(
                {
                    "component": name,
                    "tag": tag,
                    "version": version,
                    "revision": revision,
                    "image": repo,
                    "dockerfile": conf["dockerfile"],
                    "base-name": base,
                    "base-digest": digest,
                    "rolling": " ".join(rolling_tags(v, versions)),
                }
            )
            print(
                f"{repo}:{version} rebuilds as {version}-r{revision} on {base}@{digest}"
            )
    matrix = json.dumps(builds)
    print(f"matrix={matrix}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"matrix={matrix}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
