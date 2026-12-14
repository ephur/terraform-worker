# Releasing the console

The console is released from its own tags, `console-v<semver>`, separate from the worker's `v*` tags. The console requires a range of worker versions (`terraform-worker>=…` in `console/pyproject.toml`), and a release needs a worker in that range on PyPI, so release the worker first when the console needs a newer one. To cut a release, move `console/CHANGELOG.md`'s Unreleased section under the new version, then tag a commit on `master`:

    git tag console-v0.3.0 origin/master
    git push origin console-v0.3.0

The tag runs `.github/workflows/console-release.yml`, which:

1. Checks the tag is `console-v<major>.<minor>.<patch>`, optionally with `-alpha.N`, `-beta.N` or `-rc.N` (`console-v0.3.0`, `console-v0.3.0-rc.1`), and that the tagged commit is on `master`. The image and chart use that version; the Python packages use its PEP 440 form (`0.3.0rc1`). It also checks that the worker built from the tagged commit, which the image ships, and a worker on PyPI both satisfy the console's `terraform-worker` requirement.
2. Runs the console's CI: lint, tests on SQLite, MySQL and Postgres, the chart tests and the image smoke test.
3. Pushes the image, for amd64 and arm64 with SBOM and provenance, to `ghcr.io/<owner>/tfworker-console`. A final release is tagged `<version>-r1`, which never moves, and `<version>`, plus `<major>.<minor>` and `<major>` when it is the newest final release in those lines. A pre-release is tagged only `<version>`. There is no `:latest`.
4. Packages the chart with `version` and `appVersion` set to the tag's version and `image.repository` set to that image, and pushes it to `oci://ghcr.io/<owner>/charts/tfworker-console`, only after the image is pushed.
5. Publishes the wheel and sdist to PyPI as `tfworker-console` through trusted publishing, after the image and chart. Outside `ephur/terraform-worker` this is skipped unless the repository variable `PYPI_PUBLISH` is `true`.
6. Creates a GitHub release named "Console &lt;version&gt;" holding the chart, the wheel and the sdist, once PyPI was published or skipped. Its notes give the PyPI, image and chart install commands, then the release's section of `console/CHANGELOG.md` (`Unreleased` for a pre-release; a final release with no `# <version> (YYYY-MM-DD)` section fails in the version job, before anything is built), then GitHub's generated list of every pull request merged since the previous console release, worker ones included (a final release counts from the previous final release; the first has no list). A pre-release tag makes a pre-release, and a console release is never marked as the repository's latest, which stays the worker's. Re-running a failed release job uploads what is missing to the existing release.

Image tags, rebuilds and the one-time setup are shared with the worker; see [Releases](../releasing.md).

A pull request that changes the release workflow, and a manual run from the Actions tab (even one started from a tag), do a dry run: everything except logging in, pushing and releasing, with the version `0.0.0-alpha.<run number>`. The release job prints the release it would create. On a pull request the dry run skips the console's CI checks, since the pull request's own CI runs them.

GHCR makes a new package private. After the first release, make the `tfworker-console` image and `charts/tfworker-console` chart packages public (or grant access) in the owner's package settings. A fork releases to its own owner's GHCR namespace. A package of the same name that already exists under the owner must be linked to this repository (in its "Manage Actions access" settings), or the push is refused.

To package a chart by hand, as the release does: `helm package console/chart --version 0.3.0 --app-version 0.3.0`.

PyPI needs a trusted publisher before the first release: a pending publisher for `tfworker-console` (PyPI account → Publishing) with owner `ephur`, repository `terraform-worker`, workflow `console-release.yml` and environment `pypi`. The repository needs a `pypi` environment.
