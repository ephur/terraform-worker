"""Check that PyPI has a terraform-worker release the console accepts.

Usage: check_worker_floor.py <path to console/pyproject.toml> [--local VERSION]

Exits 0 when a released terraform-worker satisfies the console's requirement,
and 1 when none does or the requirement is missing. With --local, checks that
VERSION (the worker built beside the console) satisfies it instead.
"""

import json
import sys
import tomllib
import urllib.request

from packaging.requirements import Requirement

PYPI_URL = "https://pypi.org/pypi/terraform-worker/json"


def worker_requirement(pyproject_path: str) -> Requirement | None:
    with open(pyproject_path, "rb") as f:
        deps = tomllib.load(f)["project"]["dependencies"]
    for dep in deps:
        req = Requirement(dep)
        if req.name == "terraform-worker":
            return req
    return None


def released_versions() -> list[str]:
    with urllib.request.urlopen(PYPI_URL, timeout=30) as resp:
        data = json.load(resp)
    # a version whose files were all yanked can't be installed
    return [
        version
        for version, files in data["releases"].items()
        if files and not all(f.get("yanked") for f in files)
    ]


def main() -> int:
    req = worker_requirement(sys.argv[1])
    if req is None or not str(req.specifier):
        print("::error::the console must require a terraform-worker version range")
        return 1
    if len(sys.argv) == 4 and sys.argv[2] == "--local":
        local = sys.argv[3]
        if req.specifier.contains(local, prereleases=True):
            print(f"the worker built here, {local}, satisfies {req}")
            return 0
        print(f"::error::the worker built here, {local}, does not satisfy {req}")
        return 1
    matches = list(req.specifier.filter(released_versions(), prereleases=True))
    if not matches:
        print(f"::error::no terraform-worker on PyPI satisfies {req}")
        return 1
    print(f"{req} is satisfied on PyPI by {', '.join(sorted(matches))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
