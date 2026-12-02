"""Check that PyPI has a terraform-worker release the console accepts.

Usage: check_worker_floor.py <path to console/pyproject.toml>

Exits 0 when a released terraform-worker satisfies the console's requirement,
and 1 when none does or the requirement is missing.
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
    matches = list(req.specifier.filter(released_versions(), prereleases=True))
    if not matches:
        print(f"::error::no terraform-worker on PyPI satisfies {req}")
        return 1
    print(f"{req} is satisfied on PyPI by {', '.join(sorted(matches))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
