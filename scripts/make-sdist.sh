#!/bin/sh
# Build the source distribution (docs/runtime-native-release.md §3.1):
# exactly one dist/*.tar.gz that carries the libyeptris source tree
# under vendor/libyeptris/ so pip compiles the engine at install time.
# The engine coordinates come from the SSOT (leptris-runtime.toml) or
# the shared sdist job's ENGINE_REPO / ENGINE_TAG environment.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

ENGINE_REPO="${ENGINE_REPO:-}"
ENGINE_TAG="${ENGINE_TAG:-}"
if [ -z "$ENGINE_REPO" ] || [ -z "$ENGINE_TAG" ]; then
  pin="$(sh "$ROOT/scripts/engine_pin.sh")"
  [ -n "$ENGINE_REPO" ] || ENGINE_REPO="$(printf '%s\n' "$pin" | sed -n 's/^ENGINE_REPO=//p')"
  [ -n "$ENGINE_TAG" ] || ENGINE_TAG="$(printf '%s\n' "$pin" | sed -n 's/^ENGINE_TAG=//p')"
fi
export ENGINE_REPO ENGINE_TAG

sh "$ROOT/scripts/engine_fetch.sh" vendor/libyeptris

if ! python3 -c 'import build' >/dev/null 2>&1; then
  python3 -m pip install -q --upgrade build
fi
# YEPTRIS_PURE=1: the sdist stays source-only; the wheel build from it
# compiles vendor/libyeptris via setup.py instead
YEPTRIS_PURE=1 python3 -m build --sdist
