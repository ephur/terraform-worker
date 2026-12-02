#!/usr/bin/env bash
# Resolves the Python base image a Dockerfile builds on to its current digest.
# Usage: image_base.sh <Dockerfile>
#
# Writes key=value lines to stdout (and to $GITHUB_OUTPUT when it is set):
#   base-name    the image tag, e.g. python:3.13-slim
#   base-digest  the digest that tag points at now
#   base-image   both, for the BASE_IMAGE build argument
set -euo pipefail

dockerfile="${1:?usage: image_base.sh <Dockerfile>}"

python_version="$(sed -n 's/^ARG PYTHON_VERSION=//p' "${dockerfile}" | head -n 1)"
if [ -z "${python_version}" ]; then
  echo "::error::no ARG PYTHON_VERSION in ${dockerfile}" >&2
  exit 1
fi
name="python:${python_version}-slim"
digest="$(docker buildx imagetools inspect "${name}" --format '{{json .Manifest}}' | jq -r .digest)"
case "${digest}" in
  sha256:*) ;;
  *)
    echo "::error::could not resolve the digest of ${name}" >&2
    exit 1
    ;;
esac

out="$(
  echo "base-name=${name}"
  echo "base-digest=${digest}"
  echo "base-image=${name}@${digest}"
)"
echo "${out}"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "${out}" >> "${GITHUB_OUTPUT}"
fi
