"""The JSON surface's parity battery (TODO.restructure/41).

The oracle is stdlib json.loads — value-for-value (repr equality, so
NaN compares by spelling), reject-for-reject (ValueError family), and
type-for-type. Both engines are exercised: the native materializer
(when the opt-in extension is importable) and the strict-ffi walk.
"""

from __future__ import annotations

import json
import math

import pytest

from yeptris import _ffi as F
from yeptris import json as yjson

VALID = [
    '{"a": 1e3}', '{"n": -9223372036854775808}',
    '{"b": 92233720368547758089999}', '[1, 2.5, -0.0]',
    '{"u": "\\u00e9\\ud83d\\ude00"}', 'true', 'false', 'null', '"x"',
    '[[[[1]]]]', '{"dup": 1, "dup": 2}',
    '{"nested": {"k": [1, {"j": 2.5e-3}]}}',
    '  { "spaced" : [ 1 , 2 ] }  ', '{"empty": {}, "earr": []}',
    '{"z": 0.1, "big": 1e308, "neg": -1.5E+3}', '{}', '[]', '-0.5e-2',
    '{"esc": "a\\/b\\"c\\n\\t\\\\f\\b\\r"}',
    # json.loads' non-standard constants (accepted by default)
    'NaN', 'Infinity', '-Infinity', '{"a": [NaN, Infinity]}',
]

# unmarked garbage between tokens (the index skip must catch it in
# the gap validation — TODO.restructure/47's design note)
GAP_GARBAGE = ['[x1]', '{"a": 1x}', '[ tru e]', '{a:1}', '{"a"::1}', '[1 2]']

INVALID = [
    '{"a":}', '[1,]', '{"a":1}{', 'nul', "'x'", '[1 2]', '{"a" 1}',
    '', '+1', '01', '[,]', '{"a": undefined}', '[tru]', '{"a": 1,}',
    'NAN', 'infinity', '-Inf', '{"a": -InfinityX}', 'Infinityx',
]


def _engines():
    out = [("loads", yjson.loads)]
    if yjson._ext is not None:
        out.append(("native", yjson._ext.loads))
    out.append(("strict-ffi", yjson._fallback_loads))
    return out


@pytest.mark.parametrize("name,fn", _engines())
@pytest.mark.parametrize("text", VALID)
def test_matches_stdlib(name, fn, text):
    want = json.loads(text)
    got = fn(text)
    assert repr(got) == repr(want), (name, text)


@pytest.mark.parametrize("name,fn", _engines())
@pytest.mark.parametrize("text", INVALID + GAP_GARBAGE)
def test_rejects_like_stdlib(name, fn, text):
    with pytest.raises(ValueError):
        json.loads(text)
    with pytest.raises(ValueError):
        fn(text)


def test_native_error_doc_survives_the_input_buffer():
    """The native loads() keeps the str door's UTF-8 buffer alive through
    the trailing-content check and the error-document copy: releasing it
    before those reads was a heap use-after-free (garbled
    JSONDecodeError.doc and wrong trailing-space verdicts under
    PYTHONMALLOC=debug)."""
    ext = yjson._ext
    if ext is None:
        pytest.skip("native extension not built")
    assert ext.loads('{"a": 1}  ') == {"a": 1}
    assert ext.loads('[1, 2]   ') == [1, 2]
    with pytest.raises(json.JSONDecodeError) as ei:
        ext.loads('{"a": [1, 2]')
    assert ei.value.doc == '{"a": [1, 2]'
    with pytest.raises(json.JSONDecodeError) as ei2:
        ext.loads('1 x')
    assert ei2.value.doc == '1 x'


@pytest.mark.parametrize("name,fn", _engines())
def test_types(name, fn):
    v = fn('{"i": 1, "f": 1.5, "big": 99999999999999999999999, "s": "x"}')
    assert type(v["i"]) is int and type(v["f"]) is float
    assert type(v["big"]) is int and type(v["s"]) is str


@pytest.mark.parametrize("name,fn", _engines())
def test_bytes_input(name, fn):
    assert fn(b'{"a": 1}') == {"a": 1}


@pytest.mark.parametrize("name,fn", _engines())
def test_error_type_is_json_decode_error(name, fn):
    with pytest.raises(json.JSONDecodeError):
        fn("[1,]")


def test_nan_semantics():
    v = yjson.loads('{"a": NaN}')
    assert math.isnan(v["a"])


def test_hooks_delegate_to_stdlib():
    assert yjson.loads('{"a": 1.5}', parse_float=str) == {"a": "1.5"}


def test_engine_report():
    assert yjson.engine() in ("native", "strict-ffi")


def test_no_extension_falls_back(monkeypatch):
    monkeypatch.setattr(yjson, "_ext", None)
    assert yjson.engine() == "strict-ffi"
    assert yjson.loads('{"a": 1e3}') == {"a": 1000.0}


class TestDumps:
    """dumps/dump parity with the Ruby binding's JSON.dump (#138)."""

    def test_dumps_compact_matches_stdlib_shape(self):
        import json as stdlib
        v = {"a": 1, "b": [1, 2.5, True, None, "x"], "c": {"d": []}}
        s = yjson.dumps(v)
        assert isinstance(s, str)
        assert stdlib.loads(s) == v
        assert s == stdlib.dumps(v, separators=(",", ":"), ensure_ascii=False)

    def test_dumps_roundtrips_through_loads(self):
        v = {"k": [1, 2, 3], "s": "text", "n": None, "f": 1.5, "b": False}
        assert yjson.loads(yjson.dumps(v)) == v

    def test_dumps_indented_form(self):
        import json as stdlib
        s = yjson.dumps({"a": 1}, compact=False)
        assert stdlib.loads(s) == {"a": 1}

    def test_dump_writes_file_object(self):
        import io
        fp = io.StringIO()
        out = yjson.dump({"z": 0}, fp)
        assert fp.getvalue() == '{"z":0}'
        assert out == '{"z":0}'

    def test_dumps_unicode(self):
        s = yjson.dumps({"k": "café"})
        assert yjson.loads(s) == {"k": "café"}

    def test_dumps_resolvable_shaped_strings_stay_text(self):
        # yeptris-py#141: a host str shaped like exponent notation rode
        # STYLE_PLAIN and the JSON writer resolved it as a float. The
        # dump lane quotes every host str (the Ruby dump's law), so no
        # resolvable shape can re-shape.
        for s in ("1e0", "10e9", "1.5e2", "yes", "010", "~", "null", "true"):
            assert yjson.dumps(s) == json.dumps(s), s
            assert yjson.loads(yjson.dumps(s)) == s, s

    def test_dumps_resolvable_shaped_keys_stay_text(self):
        s = yjson.dumps({"1e0": "1e0", "yes": [True, 1]})
        assert yjson.loads(s) == {"1e0": "1e0", "yes": [True, 1]}

    def test_dumps_scalars_unchanged(self):
        assert yjson.dumps(1) == "1"
        assert yjson.dumps(1.5) == "1.5"
        assert yjson.dumps(True) == "true"
        assert yjson.dumps(None) == "null"


def _nest(depth):
    value = 1
    for _ in range(depth):
        value = [value]
    return value


class TestDumpsRoute:
    """The wire-is-canonical economy (#234). The contract is BYTES:
    whichever route answers -- the stdlib wire, the engine round trip,
    the entry walk -- the text is the engine's own."""

    # every class the gate decides on, on BOTH of its paths (the member
    # tests under _SMALL_WIRE, the engine's tape above it)
    DOCS = [
        None, True, 0, -7, 2 ** 63, 10 ** 40, "", "x", "1.0", "1e5", "e-mail", 'a"b\\c\nd',
        "café \U0001F600", "\x00\x1f\x7f", [], {}, [1, [2, {"3": [None, False]}]],
        {"k: v, w": "a:b", "[x]": "{y}", "": 0},
        {"version": "1.0", "items": [{"a": 1, "b": "x" * 40} for _ in range(40)]},
        {"é" * 300: ["\U0001F600" * 200, {"note": 'multi\nline "quoted" text'}]},
        [1.5, 1e-05, 1e15, 1e23, {"f": 2.0, "g": [0.1]}],
        {"pad": "x" * 600, "f": 1.5},
        {"pad": "x" * 600, "v": [1e+16]},
        {"é" * 600: 1},  # past 1024 bytes, within 1024 characters
        {"k" * 1022: 1}, {"k" * 1023: 1}, {"k" * 5000: "v" * 9000},
        {"a\\" * 600: 1},  # a long key whose wire carries escapes
        {"x" * 20000: "a long value under a short key"},
        {10 ** 1100: 1},  # past the key bound AND the int64 range
    ]

    @pytest.mark.parametrize("compact", [True, False])
    def test_bytes_are_the_engine_route(self, compact):
        encoder = yjson._WIRE_COMPACT if compact else yjson._WIRE_SPACED
        for value in self.DOCS:
            want = yjson._engine_json(encoder.encode(value).encode("utf-8"), compact)
            if want is None:  # the engine refused the wire: the walk's bytes
                want = yjson._walk_dumps(value, compact)
            assert yjson.dumps(value, compact=compact) == want, repr(value)[:60]

    def test_floats_take_the_engine_route(self):
        # #651: the canonical float printer is not CPython's repr
        assert yjson.dumps([1e-05, 1e15, 1e23]) == "[0.00001,1e+15,9.999999999999999e+22]"
        pad = "x" * 600
        assert yjson.dumps({"pad": pad, "f": 1e-05}) == '{"pad":"%s","f":0.00001}' % pad

    def test_numeric_looking_strings_do_not(self):
        # the tape classifies number TOKENS: "1.0" inside a string is a string
        small = yjson._WIRE_COMPACT.encode({"version": "1.0", "who": "e-mail: x, 2.5"})
        # under the small-wire line the member tests flag it (".0",
        # "e-") and the tape gives the exact verdict
        assert len(small) <= yjson._SMALL_WIRE and yjson._wire_is_canonical(small) is True
        assert yjson.dumps(json.loads(small)) == small
        big = yjson._WIRE_COMPACT.encode(
            {"pad": "x" * 600, "version": "1.0", "who": "e+5, 2.5", "n": [7, 8]})
        assert yjson._wire_is_canonical(big) is True
        assert yjson.dumps(json.loads(big)) == big

    def test_gate_verdicts(self):
        for wire in ('{"a":1}', "[1,2,{\"b\":null}]", '"a.b"', '"%s"' % ("x" * 600),
                     '{"a": 1}'):
            assert yjson._wire_is_canonical(wire) is True, wire[:40]
        for wire in ("[1.5]", "[1e+16]", "[1e-05]", '{"a":2.0}', "1.5", "-0.0",
                     '{"pad":"%s","f":0.5}' % ("x" * 600)):
            assert yjson._wire_is_canonical(wire) is False, wire[:40]
        # an ESCAPED lone surrogate is text; a raw one is not
        assert yjson._wire_is_canonical('{"\\ud800": 1}') is True
        assert yjson._wire_is_canonical('{"a":"\ud800"}') is False

    def test_a_quote_free_run_of_numbers_is_not_a_key(self):
        # 512+ characters without a quote: inside a literal, or bare
        # structure (a long numeric array) -- only the former is a key
        numbers = {"data": list(range(400)), "next": 1, "more": [[i, i + 1] for i in range(80)]}
        wire = yjson._WIRE_COMPACT.encode(numbers)
        data = wire.encode("utf-8")
        assert max(len(part) for part in data.split(b'"')) >= 512
        assert yjson._refused_key(data) is False
        assert yjson._wire_is_canonical(wire) is True
        long_value = {"pad": "x" * 3000, "data": list(range(400)), "next": 1}
        assert yjson._wire_is_canonical(yjson._WIRE_COMPACT.encode(long_value)) is True
        big_ints = {"data": [10 ** 80 + i for i in range(30)], "next": 1}
        assert yjson._wire_is_canonical(yjson._WIRE_COMPACT.encode(big_ints)) is True

    def test_depth_bound_stays_the_routes(self):
        assert yjson.dumps(_nest(200)) == "[" * 200 + "1" + "]" * 200
        with pytest.raises(F.EmitterError, match="nests too deeply"):
            yjson.dumps(_nest(501))  # the legacy error, unchanged

    def test_lone_surrogate_still_raises(self):
        with pytest.raises(UnicodeEncodeError):
            yjson.dumps({"a": "\ud800"})
        with pytest.raises(UnicodeEncodeError):
            yjson.dumps({"a": "x" * 600, "b": "\ud800"})

    def test_fallback_classes_are_unchanged(self):
        import datetime

        for value in ({"a": b"xy"}, datetime.date(2020, 1, 2), {1, 2}, float("nan")):
            assert yjson.dumps(value) == yjson._walk_dumps(value, True)

    def test_without_the_tape_face(self, monkeypatch):
        # an engine with no tape: no exact float oracle, so big wires
        # take the engine route -- and the bytes do not move
        monkeypatch.setattr(F, "TAPE_AVAILABLE", False)
        for value in (self.DOCS[18], self.DOCS[23], self.DOCS[25]):
            wire = yjson._WIRE_COMPACT.encode(value)
            assert len(wire) > yjson._SMALL_WIRE
            assert yjson._wire_is_canonical(wire) is False
            want = yjson._engine_json(wire.encode("utf-8"), True)
            if want is None:  # refused by the engine: the walk's bytes
                want = yjson._walk_dumps(value, True)
            assert yjson.dumps(value) == want

    def test_a_drifting_engine_disables_the_fast_path(self, monkeypatch):
        # the bytes are trusted, then VERIFIED: an engine whose writer
        # spells the probe corpus differently keeps every byte its own
        real = yjson._engine_json

        def drifting(wire, compact):
            out = real(wire, compact)
            return None if out is None else out.replace("1", "one", 1)

        monkeypatch.setattr(yjson, "_engine_json", drifting)
        monkeypatch.setattr(yjson, "_canonical", None)
        assert yjson.dumps({"a": 1, "b": "x"}) == '{"a":one,"b":"x"}'
        assert yjson._canonical is False


class TestWireEncoder:
    """The dump route's encoder (#249): one JSONEncoder per padding AND
    one reused _json C encoder object behind it.

    json.dumps builds a JSONEncoder per call, and JSONEncoder.encode()
    then builds the C encoder per call too. `check_circular` is a public
    knob that hands the C encoder a NULL marker table -- no dict insert
    and probe per container, and no state left to reset, so one object
    serves every call. The probe proves on the LOADED interpreter that
    the reused object spells every class exactly as the JSONEncoder does;
    a drift keeps the stdlib route and the bytes never move.
    """

    CORPUS = (
        {"a": [0, 1, -2, True, False, None], "b": {"c": {}}, "d": [], "e": ""},
        {"a": [1, {"b": [2, {"c": {"d": [True, None, "x"]}}]}]},
        [9223372036854775807, -9223372036854775808, 10 ** 40],
        ["\"", "\\", "\n", "\r", "\t", "\b", "\f", "\x00", "\x1f", "\x7f"],
        ["é", "\U0001F600", " ", "", "﻿", "é"],
        {"k: v, w": "a:b", "[x]": "{y}", "": 0, "\\/": "/"},
        # the scalar roots JSONEncoder.encode() answers without iterencode
        "a root", 7, 1.5, None, True, {}, [],
    )

    @pytest.mark.parametrize("compact", [True, False])
    def test_wire_encode_is_the_stdlib_wire(self, compact):
        slow = yjson._WIRE_COMPACT if compact else yjson._WIRE_SPACED
        for value in self.CORPUS:
            assert yjson.wire_encode(value, compact) == slow.encode(value), repr(value)[:60]

    def test_the_reused_object_is_in_service(self):
        # evidence, not a tautology: on a CPython with the _json scanner
        # the probe hands back TWO live encoders (a pure-Python json, or
        # one with another _json signature, legitimately answers None)
        yjson.wire_encode({"probe": 1})  # the probe runs on first use
        import json.encoder as jenc

        if getattr(jenc, "c_make_encoder", None) is None:
            assert yjson._FAST_WIRE == (None, None)
            return
        assert all(enc is not None for enc in yjson._FAST_WIRE)

    def test_a_drifting_json_keeps_the_stdlib_route(self, monkeypatch):
        # the probe is the only door: (None, None) means every byte
        # comes from the JSONEncoder, and they are the same bytes
        monkeypatch.setattr(yjson, "_FAST_WIRE", (None, None))
        for value in self.CORPUS:
            assert yjson.wire_encode(value) == yjson._WIRE_COMPACT.encode(value)
        for value in ({"a": 1}, [1, 2], "x", None, 1.5):
            want = yjson._WIRE_COMPACT.encode(value)
            assert yjson.wire_encode(value) is not None
            assert yjson.wire_encode(value) == want
            assert yjson.dumps(value) == want

    def test_the_unencodable_class_still_raises(self):
        for compact in (True, False):
            with pytest.raises(TypeError):
                yjson.wire_encode(object(), compact)
            with pytest.raises(TypeError):
                yjson.wire_encode({object(): 1}, compact)
        # the route hands those to the entry walk, which owns the verdict
        with pytest.raises(TypeError):
            yjson.dumps(object())
        # a class the stdlib encoder refuses but the entry walk has a
        # form for (a set -- the walk's !!set mapping) keeps its bytes
        assert yjson.dumps({1, 2}) == yjson._walk_dumps({1, 2}, True)

    def test_a_cycle_lands_on_the_walks_depth_cap(self):
        # check_circular=False trades ValueError("Circular reference
        # detected") for RecursionError; the route catches both and the
        # entry walk's depth cap owns the verdict -- the same error the
        # JSONEncoder route always ended at
        cyc = []
        cyc.append(cyc)
        with pytest.raises(F.EmitterError, match="nests too deeply"):
            yjson.dumps(cyc)
        cyc = {}
        cyc["self"] = cyc
        with pytest.raises(F.EmitterError, match="nests too deeply"):
            yjson.dumps(cyc)

    def test_deep_trees_answer_unchanged(self):
        for depth in (100, 200, 400):
            assert yjson.dumps(_nest(depth)) == "[" * depth + "1" + "]" * depth


class TestNativeEntries:
    """The bound C entries (#249): when the extension carries
    json_loads/json_dumps, yeptris.json.loads/dumps ARE the extension
    functions -- no Python frame on the hot path. The hook form, the
    declined trees and the probes call back into the module; the
    extension-free path keeps its own functions."""

    @staticmethod
    def _bound():
        if yjson._ext is None or getattr(yjson._ext, "json_loads", None) is None:
            pytest.skip("the native extension predates the bound entries")

    def test_the_bound_entries_are_the_c_entry_points(self):
        self._bound()
        assert yjson.loads is yjson._ext.json_loads
        assert yjson.dumps is yjson._ext.json_dumps

    def test_the_bound_loads_keeps_the_signature(self):
        self._bound()
        assert yjson.loads(s='{"a": 2}') == {"a": 2}
        assert yjson.loads('{"a": 1.5}', parse_float=str) == {"a": "1.5"}
        assert yjson.loads('{"a": 1}', parse_int=str) == {"a": "1"}
        assert yjson.loads('{"a": NaN}', parse_constant=lambda c: "C") == {"a": "C"}
        assert yjson.loads('{"a": 1}', object_hook=lambda d: list(d)) == ["a"]
        assert yjson.loads('{"a": 1, "b": 2}',
                           object_pairs_hook=lambda p: dict(reversed(p))) == {"b": 2, "a": 1}
        # explicit Nones are the default: the native path answers
        assert yjson.loads('{"a": 1}', parse_float=None, parse_int=None,
                           parse_constant=None, object_hook=None,
                           object_pairs_hook=None) == {"a": 1}
        with pytest.raises(TypeError):
            yjson.loads()
        with pytest.raises(TypeError):
            yjson.loads("{}", "{}")
        with pytest.raises(json.JSONDecodeError):
            yjson.loads('[1,]')

    def test_the_bound_dumps_keeps_the_signature(self):
        self._bound()
        assert yjson.dumps(obj={"a": 1}) == '{"a":1}'
        assert yjson.dumps({"a": 1}, compact=False) == '{"a": 1}'
        assert yjson.dumps(compact=True, obj=[1, 2]) == "[1,2]"
        assert yjson.dumps({"a": 1.5}) == '{"a":1.5}'
        assert yjson.dumps({"a": 1e-05}) == '{"a":0.00001}'
        with pytest.raises(TypeError):
            yjson.dumps()
        with pytest.raises(TypeError):
            yjson.dumps(object())
        with pytest.raises(UnicodeEncodeError):
            yjson.dumps({"a": "\ud800"})
        # the declined tree answers through the stdlib route, bytes unchanged
        assert yjson.dumps({1, 2}) == yjson._walk_dumps({1, 2}, True)
        assert yjson.dumps(float("nan")) == yjson._walk_dumps(float("nan"), True)
