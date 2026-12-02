#!/usr/bin/env bash
# Checks an immutable image tag before a build would push it.
# Usage: image_guard.sh <image:tag> <git commit>
#
# Writes exists=false when the tag is not in the registry, and exists=true
# when it is and was built from <git commit> (a re-run after a push), to
# stdout and $GITHUB_OUTPUT. Fails when the tag holds a build of another
# commit, or when the registry can't say.
set -euo pipefail

ref="${1:?usage: image_guard.sh <image:tag> <git commit>}"
commit="${2:?usage: image_guard.sh <image:tag> <git commit>}"

emit() {
  echo "exists=$1"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "exists=$1" >> "${GITHUB_OUTPUT}"
  fi
}

err="$(mktemp)"
if ! image="$(docker buildx imagetools inspect "${ref}" --format '{{json .Image}}' 2> "${err}")"; then
  if grep -qi 'not found' "${err}"; then
    emit false
    exit 0
  fi
  cat "${err}" >&2
  echo "::error::could not check whether ${ref} exists" >&2
  exit 1
fi

# a multi-platform image is keyed by platform, and every platform carries
# the same labels
revision="$(echo "${image}" | jq -r '
  (if has("config") then . else (to_entries[0].value) end)
  | .config.Labels["org.opencontainers.image.revision"] // ""')"
if [ "${revision}" = "${commit}" ]; then
  echo "${ref} was already pushed from ${commit}"
  emit true
  exit 0
fi
echo "::error::${ref} already exists, built from ${revision:-an unknown commit}; it is never replaced" >&2
exit 1
