#!/bin/sh
# The engine coordinates from the SSOT (leptris-runtime.toml) as
# KEY=VALUE lines for `>> "$GITHUB_ENV"`: ENGINE_REPO, ENGINE_VERSION,
# ENGINE_TAG (v<engine_version>). One reader for every lane — the
# workflows never inline an engine repository or tag.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
toml="$root/leptris-runtime.toml"
[ -f "$toml" ] || { echo "engine_pin: missing $toml" >&2; exit 1; }

get() {
  sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"([^\"]+)\".*/\1/p" "$toml" | head -1
}

repo="$(get engine_repo)"
version="$(get engine_version)"
[ -n "$repo" ] && [ -n "$version" ] || {
  echo "engine_pin: leptris-runtime.toml lacks engine_repo/engine_version" >&2
  exit 1
}
printf 'ENGINE_REPO=%s\nENGINE_VERSION=%s\nENGINE_TAG=v%s\n' \
  "$repo" "$version" "$version"
