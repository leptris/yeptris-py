#!/bin/bash
# Compatibility alias: the riscv64 leg's container payload is the
# generalized scripts/build_wheel_manylinux.sh (release.yml wheel-riscv64
# calls the generalized script directly; this file stays for any
# external caller and the path-gated validation workflow's history).
exec bash "$(cd "$(dirname "$0")" && pwd)/build_wheel_manylinux.sh" "$@"
