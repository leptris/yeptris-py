#!/usr/bin/env python3
"""runtime_smoke.py — the installed-package round-trip (the contract in
docs/runtime-native-release.md §3.1, leptris/.github).

Run against the INSTALLED yeptris distribution — by the shared sdist
self-test, by cibuildwheel's test command and by the published-wheel
smoke — never from inside the checkout: the script moves to a fresh
temp directory and asserts the package imported from site-packages.
Round-trips a YAML parse through the vendored libyeptris and a JSON
round-trip, prints the engine version, and exits non-zero on failure.
"""

from __future__ import annotations

import os
import pathlib
import sys
import sysconfig
import tempfile


def main() -> int:
    # never resolve imports against the checkout
    os.chdir(tempfile.mkdtemp(prefix="yeptris-smoke-"))

    import yeptris

    path = pathlib.Path(yeptris.__file__).resolve()
    if "site-packages" not in str(path) and "dist-packages" not in str(path):
        print(f"SMOKE FAIL: yeptris imported from {path} — not the installed distribution")
        return 1

    # YAML: parse + dump round-trip over the loaded libyeptris
    if yeptris.load("a: [1, 2]\nb: hello\n") != {"a": [1, 2], "b": "hello"}:
        print("SMOKE FAIL: yaml parse")
        return 1
    tree = {"n": 2, "f": 0.5, "s": "héllo", "a": [1, "two"], "nested": {"ok": True}}
    got = yeptris.load(yeptris.dump(tree))
    if got != tree:
        print(f"SMOKE FAIL: yaml round-trip {got!r} != {tree!r}")
        return 1

    # JSON: strict face round-trip (imports the native extension when
    # the wheel carries it)
    import yeptris.json as yjson

    doc = {"a": [1, 2, 3], "b": "x", "c": None, "d": True}
    if yjson.loads(yjson.dumps(doc)) != doc:
        print("SMOKE FAIL: json round-trip")
        return 1

    # Free-threaded CPython (PEP 703, yeptris-py#268): the native
    # extension must declare Py_MOD_GIL_NOT_USED — importing the
    # package must not re-enable the GIL on a cpXYt wheel.
    if sysconfig.get_config_var("Py_GIL_DISABLED") and getattr(
        sys, "_is_gil_enabled", lambda: True
    )():
        print(
            "SMOKE FAIL: the GIL was re-enabled on a free-threaded build "
            "(the native extension is missing Py_MOD_GIL_NOT_USED?)"
        )
        return 1

    print(
        f"runtime smoke OK: yeptris {yeptris.__version__} "
        f"engine {yeptris.engine_version()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
