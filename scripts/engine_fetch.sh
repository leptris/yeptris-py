#!/bin/sh
# Fetch the SSOT engine source tree into <dest>: CMakeLists.txt, cmake/,
# src/ and LICENSE*. This is the source vendored into the sdist
# (vendor/libyeptris) and built by the wheel recipe (§3.1 of
# docs/runtime-native-release.md in leptris/.github).
#
# Coordinates: ENGINE_REPO / ENGINE_TAG from the environment (the shared
# workflows set them), else read from leptris-runtime.toml. ENGINE_SRC,
# when set to an existing checkout, is used instead of a clone (local
# runs).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${1:?usage: engine_fetch.sh <dest>}"
case "$DEST" in /*) ;; *) DEST="$ROOT/$DEST" ;; esac

if [ -z "${ENGINE_REPO:-}" ] || [ -z "${ENGINE_TAG:-}" ]; then
  pin="$(sh "$ROOT/scripts/engine_pin.sh")"
  [ -n "${ENGINE_REPO:-}" ] || ENGINE_REPO="$(printf '%s\n' "$pin" | sed -n 's/^ENGINE_REPO=//p')"
  [ -n "${ENGINE_TAG:-}" ] || ENGINE_TAG="$(printf '%s\n' "$pin" | sed -n 's/^ENGINE_TAG=//p')"
fi
[ -n "${ENGINE_REPO:-}" ] && [ -n "${ENGINE_TAG:-}" ] || {
  echo "engine_fetch: ENGINE_REPO/ENGINE_TAG unknown (leptris-runtime.toml?)" >&2
  exit 1
}

TMP=""
if [ -n "${ENGINE_SRC:-}" ] && [ -d "${ENGINE_SRC}" ]; then
  SRC="$ENGINE_SRC"
else
  TMP="$(mktemp -d "${TMPDIR:-/tmp}/yeptris-engine.XXXXXX")"
  trap 'rm -rf "$TMP"' EXIT
  git clone --quiet --depth 1 --branch "$ENGINE_TAG" \
    "https://github.com/${ENGINE_REPO}.git" "$TMP"
  SRC="$TMP"
fi

[ -f "$SRC/CMakeLists.txt" ] && [ -d "$SRC/src" ] || {
  echo "engine_fetch: $SRC is not a libyeptris checkout (CMakeLists.txt + src/)" >&2
  exit 1
}

rm -rf "$DEST"
mkdir -p "$DEST"
cp "$SRC/CMakeLists.txt" "$DEST/"
[ -d "$SRC/cmake" ] && cp -R "$SRC/cmake" "$DEST/cmake"
cp -R "$SRC/src" "$DEST/src"
cp "$SRC"/LICENSE* "$DEST/" 2>/dev/null || true
echo "engine_fetch: ${ENGINE_REPO} ${ENGINE_TAG} -> $DEST"
