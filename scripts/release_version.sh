#!/usr/bin/env bash
# Works out a release's version from the pushed tag, for the release
# workflows. Usage: release_version.sh <tag prefix>, e.g. "v" or "console-v".
#
# Reads EVENT_NAME, REF_TYPE, REF_NAME, RUN_NUMBER and GITHUB_SHA, and writes
# key=value lines to stdout (and to $GITHUB_OUTPUT when it is set):
#   version         semver for images and charts (2.0.0, 2.0.0-rc.1)
#   python-version  the same version in PEP 440 (2.0.0, 2.0.0rc1)
#   prerelease      true for -alpha.N, -beta.N and -rc.N
#   publish         true only for a pushed tag; anything else is a dry run
#   image-tags      space-separated image tags for this build: the immutable
#                   <version>-r1, plus <version>, <major>.<minor> and <major>
#                   for the final releases that are newest in those lines;
#                   a pre-release gets only <version>
#   latest          true for the highest final release of all, which GitHub
#                   should mark as the repository's latest release
set -euo pipefail

prefix="${1:?usage: release_version.sh <tag prefix>}"

if [ "${EVENT_NAME:-}" = push ] && [ "${REF_TYPE:-}" = tag ]; then
  version="${REF_NAME#"${prefix}"}"
  publish=true
else
  # a dry run gets a version no release will ever use
  version="0.0.0-alpha.${RUN_NUMBER:-0}"
  publish=false
fi

semver='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-(alpha|beta|rc)\.(0|[1-9][0-9]*))?$'
if ! echo "${version}" | grep -Eq "${semver}"; then
  echo "::error::${REF_NAME:-} is not ${prefix}<major>.<minor>.<patch>, optionally followed by -alpha.N, -beta.N or -rc.N" >&2
  exit 1
fi

core="${version%%-*}"
case "${version}" in
  *-*)
    prerelease=true
    # alpha.1 -> a1, beta.1 -> b1, rc.1 -> rc1
    pre="${version#*-}"
    kind="${pre%%.*}"
    num="${pre#*.}"
    case "${kind}" in
      alpha) kind=a ;;
      beta) kind=b ;;
    esac
    python_version="${core}${kind}${num}"
    ;;
  *)
    prerelease=false
    python_version="${version}"
    ;;
esac

if [ "${publish}" = true ]; then
  if ! git tag --points-at "${GITHUB_SHA}" | grep -Fxq "${REF_NAME}"; then
    echo "::error::${REF_NAME} does not point at ${GITHUB_SHA}" >&2
    exit 1
  fi
  # only release what is on master
  git fetch --no-tags --quiet origin master
  if ! git merge-base --is-ancestor "${GITHUB_SHA}" origin/master; then
    echo "::error::${REF_NAME} is not on master" >&2
    exit 1
  fi
fi

# the highest final release among tags matching a glob, as bare semver
highest() {
  git tag --list "${prefix}$1" \
    | sed "s|^${prefix}||" \
    | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' \
    | sort -V | tail -n 1 || true
}

latest=false
if [ "${prerelease}" = true ]; then
  image_tags="${version}"
else
  major="${core%%.*}"
  minor="${core#*.}"
  minor="${minor%%.*}"
  image_tags="${version}-r1 ${version}"
  # a dry run has no tag of its own to compare against
  if [ "${publish}" = true ]; then
    if [ "$(highest "${major}.${minor}.*")" = "${version}" ]; then
      image_tags="${image_tags} ${major}.${minor}"
    fi
    if [ "$(highest "${major}.*")" = "${version}" ]; then
      image_tags="${image_tags} ${major}"
    fi
    if [ "$(highest "*")" = "${version}" ]; then
      latest=true
    fi
  fi
fi

out="$(
  echo "version=${version}"
  echo "python-version=${python_version}"
  echo "prerelease=${prerelease}"
  echo "publish=${publish}"
  echo "image-tags=${image_tags}"
  echo "latest=${latest}"
)"
echo "${out}"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "${out}" >> "${GITHUB_OUTPUT}"
fi
