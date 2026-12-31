"""Free-threaded CPython (PEP 703) — yeptris-py#268.

The native extension is multi-phase initialized with the Py_mod_gil
slot set to Py_MOD_GIL_NOT_USED, so importing it on a free-threaded
interpreter must not re-enable the GIL. Its process-wide caches (the
JSON key cache, the wire-string cache, the registered json module and
the wire-probe state) take critical sections under the GIL-free build;
the stress below hammers all of them from many threads at once.

These tests are gated on a free-threaded interpreter
(``Py_GIL_DISABLED``): on a GIL build they skip cleanly.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from yeptris import cbor, json as yjson

try:
    import threading
except ImportError:  # pragma: no cover - interpreter built without threads
    threading = None

_ROOT = str(Path(__file__).resolve().parents[1])
_GIL_DISABLED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
_NATIVE = yjson._ext is not None


def test_import_keeps_the_gil_disabled():
    """Importing the package on a free-threaded interpreter must not
    re-enable the GIL (a module without Py_MOD_GIL_NOT_USED makes
    CPython 3.13+ turn the GIL back on and warn)."""
    if not _GIL_DISABLED:
        pytest.skip("not a free-threaded interpreter (Py_GIL_DISABLED unset)")
    if not hasattr(sys, "_is_gil_enabled"):
        pytest.skip("this build exposes no sys._is_gil_enabled()")
    if not _NATIVE:
        pytest.skip("the opt-in native extension is not built")
    # a fresh interpreter: pytest and its own extension modules could
    # have touched the GIL state before the import under test
    script = (
        f"import sys; sys.path.insert(0, {_ROOT!r})\n"
        "import sysconfig\n"
        "assert sysconfig.get_config_var('Py_GIL_DISABLED')\n"
        "import yeptris.json as y\n"
        "assert y._ext is not None, 'native extension absent'\n"
        "y.loads('{\"a\": 1}')\n"
        "y.dumps({'a': [1, 2]})\n"
        "assert sys._is_gil_enabled() is False, 'the GIL was re-enabled on import'\n"
    )
    env = dict(os.environ, PYTHON_GIL="0")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "global interpreter lock" not in proc.stderr.lower(), proc.stderr


def _docs():
    repeated = {f"key_{i}": {"name": f"value_{i}", "tags": ["a", "b", "a"]} for i in range(40)}
    wide = {f"k{i}": i for i in range(1500)}  # > the 1024-slot key cache
    return [
        json.dumps({"a": 1, "b": 2, "a": 3}, separators=(",", ":")),
        json.dumps(repeated, separators=(",", ":")),
        json.dumps(wide, separators=(",", ":")),
        json.dumps(
            {"u": "ho\u00e9\U0001f600", "e": 'line\nbreak "quoted" \\'},
            separators=(",", ":"),
        ),
    ]


def _tree():
    return {
        "k" * 10: ["s" * 10, "s" * 10, {"nested": [1, 2, 3]}],
        "esc": 'a"b\\c\nd',
        "wide": {f"k{i}": f"v{i}" for i in range(1200)},
        "u": "héllo 😀",
    }


@pytest.mark.skipif(not _GIL_DISABLED, reason="free-threaded interpreter only (PEP 703)")
def test_concurrent_loads_dumps_and_cbor():
    if threading is None:
        pytest.skip("this interpreter has no threading module")
    if not _NATIVE:
        pytest.skip("the opt-in native extension is not built")
    texts = _docs()
    expected_docs = [json.loads(t) for t in texts]
    tree = _tree()
    expected_wire = yjson.dumps(tree)
    cbor_value = {"key": "value", "list": [1, 2, "s" * 20]}
    expected_cbor = cbor.dump(cbor_value)
    workers = min(8, os.cpu_count() or 1)
    barrier = threading.Barrier(workers)
    iters = 25

    def work(_):
        barrier.wait(timeout=60)
        for _ in range(iters):
            for text, want in zip(texts, expected_docs):
                if yjson.loads(text) != want:
                    raise AssertionError("native loads drift")
                if yjson._ext.loads(text) != want:
                    raise AssertionError("native materializer drift")
            if yjson.dumps(tree) != expected_wire:
                raise AssertionError("native dumps drift")
            if cbor.dump(cbor_value) != expected_cbor:
                raise AssertionError("native cbor dump drift")
            if cbor.load(expected_cbor) != cbor_value:
                raise AssertionError("native cbor load drift")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, i) for i in range(workers)]
        for fut in futures:
            fut.result(timeout=300)
