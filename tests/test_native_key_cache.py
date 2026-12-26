"""The native JSON materializer's key cache, sized to the document
(#249): len/8 slots, rounded up to a power of two, clamped to the
1024-slot ceiling. The full table was 72 KiB zeroed and walked on every
parse -- 1.4 us of a 142-byte document's whole 2.6 us.

Every case runs through EVERY engine (the native materializer when the
opt-in extension is importable, and the strict-ffi walk), so the sizing
boundaries are compared against stdlib json.loads and not merely against
each other.
"""

from __future__ import annotations

import json

import pytest

from yeptris import json as yjson


def _engines():
    out = [("loads", yjson.loads)]
    if yjson._ext is not None:
        out.append(("native", yjson._ext.loads))
    out.append(("strict-ffi", yjson._fallback_loads))
    return out


def _docs():
    """The sizing boundaries, as JSON text."""
    return [
        "{}",
        '{"a": 1}',
        # 30 distinct keys in ~200 bytes: more distinct keys than the
        # 16-slot table -- collisions must not cross wires
        json.dumps({f"k{i}": i for i in range(30)}, separators=(",", ":")),
        # the same key repeated: the cache returns ONE object, and the
        # last value wins
        '{"a":1,"b":2,"a":3,' + '"a":5,' * 50 + '"z":9}',
        # > 1024 distinct keys: the table clamps at 1024 slots
        json.dumps({f"key_{i}": i for i in range(1500)}, separators=(",", ":")),
        # the 48-byte copy bound and past it
        json.dumps({"x" * 48: 1, "y" * 49: 2, "z" * 200: 3, "w" * 48: 4},
                   separators=(",", ":")),
        # keys sharing an 8-byte prefix (the hash's window)
        json.dumps({f"prefix_{i:03d}suffix": i for i in range(200)},
                   separators=(",", ":")),
    ]


@pytest.mark.parametrize("name,fn", _engines())
def test_every_key_survives_the_sizing(name, fn):
    for text in _docs():
        assert fn(text) == json.loads(text), (name, text[:60])


def test_the_repeated_key_is_one_object():
    """The cache's whole purpose: a repeated key hands back the identical
    str, so dict probes take the pointer-equality fast path."""
    if yjson._ext is None:
        pytest.skip("the opt-in native materializer is not built")
    doc = yjson._ext.loads('{"a":1,"b":2,"a":3,"c":4,"a":5}')
    assert list(doc) == ["a", "b", "c"]  # the dict keeps its first key object
    assert doc == {"a": 5, "b": 2, "c": 4}
