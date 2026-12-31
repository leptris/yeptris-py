#!/bin/sh
# Build the libyeptris shared library for the wheel recipe — the
# cibuildwheel before-all hook (scripts/cibw_env.sh) calls this once
# per cell. Fetches the SSOT engine source into vendor/libyeptris,
# builds the shared library there (macOS universal2: arm64 + x86_64
# slices built separately and lipo'd — the engine's per-ISA TU pick is
# single-arch), and grafts the engine source into yeptris/_vendor/ for
# the packaging doctrine (python_artifacts_gate.py).
#
# Environment: ENGINE_REPO / ENGINE_VERSION / ENGINE_TAG / ENGINE_SRC
# (from the shared workflow or leptris-runtime.toml), PKG_TAG (the
# grafted rebuild notes), ENGINE_MACOS_UNIVERSAL=1 (universal2 cell),
# ENGINE_WIN_ARCH (x86|AMD64|ARM64 — the MSVC target).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
DEST="vendor/libyeptris"

# the images ship git (pypa/manylinux builds it in); a minimal Alpine
# base would not — install it only when the clone needs it
if [ -z "${ENGINE_SRC:-}" ] && ! command -v git >/dev/null 2>&1; then
  if command -v apk >/dev/null 2>&1; then
    apk add --no-cache git
  fi
fi

sh "$ROOT/scripts/engine_fetch.sh" "$DEST"

engine_cmake_args() {
  # $1 = build dir, $2 = generator arch flag(s) (may be empty)
  # shellcheck disable=SC2086
  cmake -S "$DEST" -B "$1" $2 \
    -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
    -DYEPTRIS_BUILD_CLI=OFF -DYEPTRIS_BUILD_BENCHMARKS=OFF \
    -DYEPTRIS_BUILD_SHARED=ON
}

case "$(uname -s)" in
  Darwin)
    if [ "${ENGINE_MACOS_UNIVERSAL:-0}" = "1" ]; then
      for a in arm64 x86_64; do
        cmake -S "$DEST" -B "$DEST/build-$a" \
          -DCMAKE_OSX_ARCHITECTURES="$a" -DCMAKE_OSX_DEPLOYMENT_TARGET=11.0 \
          -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
          -DYEPTRIS_BUILD_CLI=OFF -DYEPTRIS_BUILD_BENCHMARKS=OFF \
          -DYEPTRIS_BUILD_SHARED=ON
        cmake --build "$DEST/build-$a" --config Release
      done
      mkdir -p "$DEST/build-uni"
      lipo -create \
        "$DEST/build-arm64/src/libyeptris.0.dylib" \
        "$DEST/build-x86_64/src/libyeptris.0.dylib" \
        -output "$DEST/build-uni/libyeptris.0.dylib"
      ln -sf libyeptris.0.dylib "$DEST/build-uni/libyeptris.dylib"
      echo "engine universal2 archs: $(lipo -archs "$DEST/build-uni/libyeptris.0.dylib")"
    else
      engine_cmake_args "$DEST/build" ""
      cmake --build "$DEST/build" --config Release
    fi
    ;;
  MINGW*|MSYS*|CYGWIN*)
    ARCH_FLAGS=""
    case "${ENGINE_WIN_ARCH:-}" in
      x86) ARCH_FLAGS="-A Win32" ;;
      ARM64) ARCH_FLAGS="-A ARM64" ;;
      AMD64) ARCH_FLAGS="-A x64" ;;
    esac
    # shellcheck disable=SC2086
    cmake -S "$DEST" -B "$DEST/build" $ARCH_FLAGS \
      -DBUILD_TESTING=OFF -DYEPTRIS_BUILD_CLI=OFF \
      -DYEPTRIS_BUILD_BENCHMARKS=OFF -DYEPTRIS_BUILD_SHARED=ON
    cmake --build "$DEST/build" --config Release
    ;;
  *)
    # cmake >= 3.20 is the engine's floor; the manylinux/musllinux
    # images ship no cmake, so install the PyPI wheel into the
    # image's own interpreter (the wheel matches the container libc)
    if command -v cmake >/dev/null 2>&1; then
      set -- $(cmake --version | head -1 | sed -nE 's/.* ([0-9]+)\.([0-9]+).*/\1 \2/p')
      if [ "${1:-0}" -gt 3 ] || { [ "${1:-0}" -eq 3 ] && [ "${2:-0}" -ge 20 ]; }; then
        HAVE_CMAKE=1
      else
        HAVE_CMAKE=0
      fi
    else
      HAVE_CMAKE=0
    fi
    if [ "$HAVE_CMAKE" != "1" ]; then
      PY=""
      if [ -x /opt/python/cp39-cp39/bin/python3 ]; then
        PY=/opt/python/cp39-cp39/bin/python3
      elif command -v python3 >/dev/null 2>&1; then
        PY="$(command -v python3)"
      fi
      [ -n "$PY" ] || { echo "ci_engine_build: no python to install cmake" >&2; exit 1; }
      "$PY" -m pip install -q cmake
    fi
    engine_cmake_args "$DEST/build" ""
    cmake --build "$DEST/build" --config Release
    ;;
esac

PKG_TAG="${PKG_TAG:-unpinned}" sh "$ROOT/scripts/graft_engine_source.sh" "$ROOT/$DEST"
