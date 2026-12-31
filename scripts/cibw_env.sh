#!/bin/sh
# cibuildwheel per-cell recipe for yeptris-py (docs/runtime-native-release.md
# §3.1 in leptris/.github). The shared wheels job runs this on the
# runner before cibuildwheel with CELL_PLATFORM, CELL_OS, CELL_ARCH,
# ENGINE_REPO, ENGINE_VERSION, ENGINE_TAG, PACKAGE_VERSION and
# PLAN_CIBW_ENVIRONMENT set; it prints CIBW_*=VALUE lines (the
# workflow-owned keys — CIBW_BUILD, CIBW_ARCHS_*, the container engine
# and the image pins — are never emitted here).
#
# the build: scripts/ci_engine_build.sh fetches the SSOT engine source,
# builds the shared library and grafts the sources; setup.py then
# vendors the library into yeptris/_platform/<v>/ and compiles the
# abi3 extension against it (YEPTRIS_VENDOR=1, bdist_wheel py_limited_api
# from the SSOT floor).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "${PACKAGE_VERSION:-}" ]; then
  PACKAGE_VERSION="$(sed -nE 's/^version = "([^"]+)".*/\1/p' "$ROOT/pyproject.toml" | head -1)"
fi
PKG_TAG="v${PACKAGE_VERSION}"

case "${CELL_OS:-}" in
  Windows)
    echo "CIBW_BEFORE_ALL_WINDOWS=bash scripts/ci_engine_build.sh"
    echo "CIBW_ENVIRONMENT=YEPTRIS_VENDOR=1 PKG_TAG=${PKG_TAG} ENGINE_WIN_ARCH=${CELL_ARCH:-AMD64}"
    # delvewheel repair resolves the pyd's yeptris.dll import; the DLL is
    # vendored into yeptris/_platform/v<engine version>/ (setup.py), so
    # point the repair at that directory (without it: "Unable to find
    # library: yeptris.dll").
    if [ -n "${ENGINE_VERSION:-}" ]; then
      echo "CIBW_REPAIR_WHEEL_COMMAND_WINDOWS=delvewheel repair --add-path {project}/yeptris/_platform/v${ENGINE_VERSION} -w {dest_dir} {wheel}"
    fi
    ;;
  macOS)
    echo "CIBW_BEFORE_ALL_MACOS=sh scripts/ci_engine_build.sh"
    # deployment target 11.0 (the arm64 floor) and the matching
    # universal2 platform tag — the engine slices lipo at 11.0
    echo "CIBW_ENVIRONMENT=YEPTRIS_VENDOR=1 PKG_TAG=${PKG_TAG} ENGINE_MACOS_UNIVERSAL=1 MACOSX_DEPLOYMENT_TARGET=11.0 _PYTHON_HOST_PLATFORM=macosx-11.0-universal2"
    ;;
  *)
    echo "CIBW_BEFORE_ALL_LINUX=sh scripts/ci_engine_build.sh"
    echo "CIBW_ENVIRONMENT=YEPTRIS_VENDOR=1 PKG_TAG=${PKG_TAG}"
    ;;
esac

# cibuildwheel runs tests from a temp dir (never the checkout): the
# {project} placeholder names the source tree the script lives in
echo "CIBW_TEST_COMMAND=python {project}/scripts/runtime_smoke.py"
