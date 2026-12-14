# Releases

The worker and the console are released separately, each from its own tags:

| | Worker | Console |
|---|---|---|
| Tag | `v<major>.<minor>.<patch>` | `console-v<major>.<minor>.<patch>` |
| PyPI | `terraform-worker` | `tfworker-console` |
| Image | `ghcr.io/ephur/terraform-worker` | `ghcr.io/ephur/tfworker-console` |
| Helm chart | none | `oci://ghcr.io/ephur/charts/tfworker-console` |
| Changelog | `CHANGELOG.md` | `console/CHANGELOG.md` |
| Workflow | `worker-release.yml` | `console-release.yml` |

Either tag can carry a pre-release suffix, `-alpha.N`, `-beta.N` or `-rc.N`. On PyPI that becomes `aN`, `bN` or `rcN`, which pip installs only when asked for (`--pre` or an exact version).

## Installing a release

The worker:

```sh
pip install terraform-worker==2.0.0
# with the dependency versions the release was tested with
pip install terraform-worker==2.0.0 -c terraform-worker-2.0.0-constraints.txt
```

Each GitHub release attaches `terraform-worker-<version>-constraints.txt`, named with the PyPI version (`2.0.0rc1` for `v2.0.0-rc.1`), a pip constraints file exported from `uv.lock`. Use it when installing into a tool container, so the container gets the same dependencies CI tested rather than the newest ones the version ranges allow.

The worker image holds the worker and a `terraform` binary, and its entrypoint is `bash`:

```sh
docker run --rm ghcr.io/ephur/terraform-worker:2.0.0 -c 'worker --version'
```

The console is installed from PyPI, its image or its chart; see [Installing the console](console/install.md).

## Image tags

Every image build has an immutable revision tag, and a few tags follow the newest revision:

| Tag | Points at | Moves? |
|---|---|---|
| `2.0.1-r3` | one build of 2.0.1 | never |
| `2.0.1` | the newest build of 2.0.1 | when 2.0.1 is rebuilt |
| `2.0` | the newest build of the newest 2.0.x | on a rebuild or a new 2.0 patch |
| `2` | the newest build of the newest 2.x | on a rebuild or a new 2.x release |

The release itself is `-r1`. A rebuild is built from the release's tag, with the same Python dependencies from `uv.lock`, the same Terraform and the same uv, on a newer Python base image. What changes is the base: Debian packages, the Python patch release (3.13.x), and the packages the image installs (`git`, `openssh-client`, `ca-certificates`), at their current versions. A fix in a Python dependency or a new Terraform version needs a new release.

A pre-release is tagged only `<version>` (`2.0.0-rc.1`) and is never rebuilt. There is no `latest` tag.

Pin `<version>-rN` to know exactly what runs, and let a bot move the revision; or pin `<version>` to take rebuilds with no code change. A host that already pulled `<version>` keeps its copy until it pulls again, so on Kubernetes that needs `imagePullPolicy: Always` and a restart; pinning `-rN` and letting a bot move it is more predictable. Each image's labels record its version and revision (`org.opencontainers.image.version`), the commit it was built from (`org.opencontainers.image.revision`) and its base image (`org.opencontainers.image.base.name` and `base.digest`). Images carry an SBOM and build provenance.

`-rN` is a semver pre-release, so tools that follow semver ranges, such as Flux or Argo CD Image Updater, skip revision tags unless told otherwise. Allowing pre-releases doesn't fix that: as semver, `2.0.1-r3` sorts below `2.0.1` and `-r10` below `-r9`. Follow `<version>` with those tools, or use a policy that extracts the revision number. Renovate follows revisions with regex versioning:

```json
{
  "packageRules": [
    {
      "matchDatasources": ["docker"],
      "matchPackageNames": [
        "ghcr.io/ephur/terraform-worker",
        "ghcr.io/ephur/tfworker-console"
      ],
      "versioning": "regex:^(?<major>\\d+)\\.(?<minor>\\d+)\\.(?<patch>\\d+)-r(?<build>\\d+)$"
    }
  ]
}
```

## Rebuilds

The `Image rebuild` workflow runs daily. For the worker and the console, it takes the newest final release of the two newest minor lines (with 2.0, 2.1 and 2.2 released, the newest 2.2.x and 2.1.x) and compares the digest of the Python base image their Dockerfile names (`python:3.13-slim`) with the digest recorded in the release's image. When the base has moved, it:

1. checks out the release tag and builds it without cache on the new base, pinned by digest, for amd64 and arm64;
2. pushes the next revision, `<version>-r<N+1>`, refusing to replace one that exists;
3. reports a Trivy scan of it (HIGH and CRITICAL), without holding it back;
4. moves `<version>`, and `<major>.<minor>` and `<major>` when the release is the newest final in those lines.

The official Python images are rebuilt when Debian publishes updates, so a moved digest is the signal that OS fixes are available. The runtime stage also runs `apt-get upgrade`, for anything newer than the base. To rebuild by hand, run the workflow from the Actions tab. Pick the component (`worker`, `console` or `all`), optionally name one final release (including one outside the two newest lines), and tick force to rebuild when the base hasn't moved. A named release has to be a release of at least one chosen component.

## Cutting a release

1. If the console needs a newer worker, release the worker first.
2. Open a pull request that moves the changelog's `Unreleased` section under the new version, with the date. Release candidates don't get a section of their own: their changes stay under `Unreleased`, and the final release's pull request renames it. The heading is `# <version>` followed by the date, such as `# 2.2.0 (2026-12-14)`: a final release whose changelog has no entries under a `# <version>` heading fails before anything is built.
3. For a console release, check the `terraform-worker` range in `console/pyproject.toml`. Raise its floor to the oldest worker that has everything the console reads from `tfworker.report`.
4. Merge, then tag the merge commit on `master` and push the tag:

   ```sh
   git tag v2.0.0 origin/master
   git push origin v2.0.0
   ```

The workflow checks that the tag is well formed and on `master`, runs the component's CI, and then builds and publishes. PyPI is published after the image (and the console's chart), so a failed build never leaves an upload behind, and the GitHub release is created last. Its notes give the install lines and then the changelog: a final release's `# <version>` section, and a pre-release's `Unreleased` section (or, once the release pull request has renamed it, the version's section). A final release is the repository's latest GitHub release only when it is the highest final worker release; console releases are never marked latest. A pull request that changes a release workflow, and a manual run, do a dry run that publishes nothing; on a pull request the dry run skips the CI checks, which the pull request's own CI already runs. See [Releasing the console](console/releasing.md) for the console's steps.

Re-running a failed release with "Re-run failed jobs" picks up where it stopped. A re-run never replaces a released image: before building, the release checks its immutable tag (`<version>-r1`, or a pre-release's `<version>`). If that tag was already pushed from the same commit, the image job skips the build and the run carries on; if it holds a build of another commit, the job fails. New builds of a released version only come from the rebuild workflow.

## Setup

Once, before the first release:

- On PyPI, a trusted publisher for each project: owner `ephur`, repository `terraform-worker`, environment `pypi`, and workflow `worker-release.yml` for `terraform-worker` or `console-release.yml` for `tfworker-console`. For a project that doesn't exist yet, add it as a pending publisher under the account's Publishing settings; the first upload creates it.
- In the repository, an environment named `pypi`. Limiting its deployment tags to `v*` and `console-v*` keeps anything else from using it. Adding a required reviewer makes every release wait for approval before PyPI, after the image (and chart) are pushed.
- A tag ruleset that restricts creating, updating and deleting `v*` and `console-v*` tags, with Repository admin in its bypass list (without a bypass, nobody can create a release tag).
- After the first push of each image and chart, make the GHCR packages public.

A fork's release workflows publish its images, chart and GitHub releases under the fork's own owner. They skip PyPI unless the fork sets the repository variable `PYPI_PUBLISH` to `true` and has its own trusted publisher.
