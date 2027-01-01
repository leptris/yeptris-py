"""Strict JSON (RFC 8259) — json.loads-compatible (TODO.restructure/41).

Two engines, one contract:

1. the native materializer (``yeptris._native`` — opt-in build): the
   fused scan-kernel descent, the Ruby win's shape
2. the strict-parse ctypes walk: ``yeptris_parse_json`` is the
   validator gate, then the columnar value stream converts under
   JSON rules — in strict JSON every PLAIN scalar record can only be
   a degraded number (real strings are quoted), so int64-overflow
   integers rebuild exactly from their text.

Hook arguments (parse_float, parse_int, parse_constant, object_hook,
object_pairs_hook) delegate to stdlib json.loads: hooks are stdlib
machinery and the fast paths exist for the default conversions.
"""

from __future__ import annotations

import ctypes
import json as _stdlib_json
import re
import struct
import sys
import typing as _typing
from json import JSONDecodeError  # noqa: F401 — the surface's error type

# _ffi FIRST: it eagerly loads the vendored libyeptris by absolute
# path — on Windows the loader then binds _native.pyd's yeptris.dll
# import to the already-loaded module (no PATH/add_dll_directory need)
from . import _ffi as F

# the per-version twin (_native_fast) preferred, the abi3 baseline behind it
_ext = F.load_native()

from ._loader import (
    _V_ALIAS,
    _V_ANCHOR,
    _V_BOOL,
    _V_CLOSE,
    _V_DOC,
    _V_FLOAT,
    _V_INT,
    _V_MAP,
    _V_NULL,
    _V_SEQ,
    _V_STR,
)

_BITS_TO_DOUBLE = struct.Struct("<q").pack, struct.Struct("<d").unpack


class _WalkError(Exception):
    """The gate passed but the stream shape is not JSON — ours, not
    the input's; reported as an invalid-JSON error all the same."""

    def __init__(self, pos: int):
        super().__init__(pos)
        self.pos = pos


def _json_str(tag: int, plain: int, off: int, ln: int, arena: bytes):
    text = arena[off:off + ln] if ln else b""
    if tag == F.TAG_INT:
        return int(text, 10)
    if tag == F.TAG_FLOAT:
        return float(text)
    if tag == F.TAG_NULL:
        return None
    if tag == F.TAG_BOOL:
        return text == b"true"
    if plain:
        # strict JSON passed the gate: an unquoted scalar the resolver
        # left a string is an integer beyond int64 — exact from its
        # text (json.loads' behavior)
        return int(text, 10)
    return text.decode("utf-8")


def _place(stack: list, pending: list, v) -> bool:
    """Place a completed value; True when it landed at top level."""
    if not stack:
        return True
    parent = stack[-1]
    if type(parent) is list:
        parent.append(v)
    else:
        key = pending[-1]
        if key is None:
            pending[-1] = v
        else:
            pending[-1] = None
            parent[key] = v
    return False


def _walk_columns(b: bytes):
    kinds, tags, _is_keys, bools, offs, lens, pays, arena, closer = F.drain_columns(
        b, F.SCHEMA_12_CORE)
    try:
        root = None
        placed = False
        stack: list = []
        pending: list = [None]
        for i, kind in enumerate(kinds):
            if kind == _V_DOC or kind == _V_ANCHOR:
                continue
            if kind == _V_STR:
                v = _json_str(tags[i], bools[i], offs[i], lens[i], arena)
            elif kind == _V_INT:
                v = pays[i]
            elif kind == _V_FLOAT:
                v = _BITS_TO_DOUBLE[1](_BITS_TO_DOUBLE[0](pays[i]))[0]  # payload is the double's int64 bits
            elif kind == _V_BOOL:
                v = bools[i] == 1
            elif kind == _V_NULL:
                v = None
            elif kind == _V_MAP or kind == _V_SEQ:
                v = {} if kind == _V_MAP else []
                _place(stack, pending, v)
                stack.append(v)
                pending.append(None)
                continue
            elif kind == _V_CLOSE:
                v = stack.pop()
                pending.pop()
                if not stack:
                    root, placed = v, True
                continue
            else:  # _V_ALIAS: strict JSON has none
                raise _WalkError(i)
            if _place(stack, pending, v):
                root, placed = v, True
        if not placed:
            raise _WalkError(0)
        return root
    finally:
        closer()


def _fallback_loads(s):
    b = s.encode("utf-8") if isinstance(s, str) else s
    try:
        F.parse_json_strict(b)  # the gate: anything RFC 8259 rejects is rejected
    except F.ParseError:
        # json.loads' non-standard constants (NaN/Infinity by default)
        # fail the RFC gate — delegate exactly that quirk: stdlib accepts
        # only this extension beyond the gate, so gate-reject +
        # stdlib-accept is precisely the constant case
        try:
            return _stdlib_json.loads(s)
        except ValueError:
            raise JSONDecodeError("invalid JSON", "", 0) from None
    try:
        return _walk_columns(b)
    except _WalkError as e:
        raise JSONDecodeError("invalid JSON", "", e.pos) from None


def _hooks_loads(s, parse_float=None, parse_int=None, parse_constant=None,
                 object_hook=None, object_pairs_hook=None):
    """The hook form of loads(): the stdlib machinery owns every hook."""
    return _stdlib_json.loads(
        s, parse_float=parse_float, parse_int=parse_int,
        parse_constant=parse_constant, object_hook=object_hook,
        object_pairs_hook=object_pairs_hook)


def loads(s, *, parse_float=None, parse_int=None, parse_constant=None,
          object_hook=None, object_pairs_hook=None):
    if parse_float or parse_int or parse_constant or object_hook or object_pairs_hook:
        return _hooks_loads(s, parse_float, parse_int, parse_constant,
                            object_hook, object_pairs_hook)
    if _ext is not None:
        return _ext.loads(s)
    return _fallback_loads(s)


def engine() -> str:
    """Which engine loads() uses — evidence for the smoke/profile."""
    return "native" if _ext is not None else "strict-ffi"


__all__ = [
    "loads",
    "dumps",
    "dump",
    "decode",
    "Decoder",
    "Struct",
    "ValidationError",
    "engine",
    "JSONDecodeError",
]

# --- dumps: the wire-is-canonical economy (#234) --------------------------
# This face has no C extension, and the only C-speed walker of a host
# tree ctypes can reach is CPython's own JSON encoder: the stdlib wire
# IS this route's floor. What the route removes is everything the old
# one did after it -- the engine round trip (parse + serialize + two
# copies), a quarter to a third of the old dump. Whenever the wire
# carries no float and the engine accepts it, the canonical writer
# would hand back exactly these bytes.
#
# The gate never lets a differing byte through:
#   * floats are the ONE class whose canonical spelling can differ
#     from CPython's repr (#651: 1e-05 -> 0.00001, 1e+15, 1e+23). The
#     engine's strict tape classifies every number token itself
#     (YEP_T_FLOAT), so a string that merely looks numeric ("1.0")
#     never forces the detour; on small wires three member tests settle
#     the common case first and only what they flag reaches the tape.
#   * whatever the engine's parse refuses -- nesting past its bound, a
#     simple key past 1024 characters, a lone surrogate -- takes the
#     engine route, which owns that behaviour (there the entry walk's
#     bytes are its own).
#   * the bytes are TRUSTED, then VERIFIED: _probe_canonical proves on
#     the loaded engine, once per process, that the canonical writer
#     emits the stdlib wire for every non-float class. A mismatch (an
#     engine with another escape table) disables the fast path: the
#     bytes stay the engine's.
# Past the gate the ctypes-only design has exactly one lever left, and
# #249 took it: `json.dumps` is not the floor -- the ENCODE is. The
# function pays a JSONEncoder construction per call, a _json C encoder
# construction per call, and a circular-marker dict insert + probe per
# container, none of which is the walk that produces the bytes (the
# encoders below). What remains after that IS the C encoder's own walk,
# and beating THAT means replacing the encoder -- a C extension.

# One encoder per padding, built once, and BEHIND each one a single
# reused _json C encoder object (#249). json.dumps constructs a
# JSONEncoder per call (a fifth of a small document's whole encode) --
# and JSONEncoder.encode() then constructs the C encoder per call too.
# The only state that object carries between calls is its
# circular-reference marker table, and `check_circular` is a public
# knob: False hands the C encoder a NULL table, which skips a dict
# insert and probe per container AND leaves nothing to reset, so one
# object serves every call. Measured on the serialbench documents
# (CPython 3.12, process CPU time, 9 interleaved pairs): the NULL table
# alone 1.24-1.26x at 186 KB / 2.3 MB, the reuse on top of it 1.75x at
# 142 B -- the encode was 84% of a small document's whole dump. A cycle
# then raises RecursionError instead of ValueError: both reach the
# entry walk, whose depth cap owns the verdict.
_WIRE_COMPACT = _stdlib_json.JSONEncoder(
    separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    check_circular=False)
_WIRE_SPACED = _stdlib_json.JSONEncoder(
    separators=(", ", ": "), ensure_ascii=False, allow_nan=False,
    check_circular=False)

# YEP_T_FLOAT (tape.h)
_TAPE_FLOAT = b"\x05"

# Below this wire size the tape's fixed cost beats its per-byte work,
# so three member tests settle the common case first (the crossover
# against the tape measured at ~0.5 KB on CPython 3.10). What they
# flag goes to the tape for the exact verdict; the key bound and the
# depth bound cannot be reached by a wire this short at all -- every
# nesting level and every literal spends two of its characters.
_SMALL_WIRE = 512

# Every float CPython's repr emits has a fraction or a signed exponent
# -- ddd.ddd, ddd.ddde+-xx, de+-xx -- and an integer has neither. The
# same shapes inside a string literal ("1.0", "e-mail") are false
# positives: they only send the document on to the tape. repr always
# spells the exponent marker in lower case.
_RX_FRACTION = re.compile(r"[.][0-9]")

# A simple key past the engine's 1024-character bound (quotes
# included) is the ONE other wire its parse refuses -- the route then
# falls to the entry walk, whose bytes are its own. In a wire without
# escapes every quote delimits a literal, and any literal of
# 2 * _WINDOW - 1 characters contains an aligned _WINDOW run holding
# no quote at all: the scan below costs one find() per window.
_WINDOW = 512
_KEY_SPAN = 1024

# The lenient tape settles the key bound's verdict on ASCII input only
# (non-ASCII takes the strict route), so a non-ASCII wire is read
# through an ASCII shadow: every byte count and the whole structure
# are kept, and the verdict is the same one or a stricter one (keys
# are then measured in bytes).
_SHADOW = bytes(range(128)) + b"x" * 128

# The probe corpus: one sample per class whose canonical spelling
# could ever drift from the stdlib wire -- structure and the literal
# words, integers through and beyond int64, every escape CPython emits
# plus DEL (raw), non-ASCII (raw UTF-8, combining, astral), and the
# separator characters inside keys and strings.
_PROBE = (
    {"a": [0, 1, -2, True, False, None], "b": {"c": {}}, "d": [], "e": ""},
    {"a": [1, {"b": [2, {"c": {"d": [True, None, "x"]}}]}]},
    [9223372036854775807, -9223372036854775808, 9223372036854775808,
     -(10 ** 40), 10 ** 40],
    ["\"", "\\", "\n", "\r", "\t", "\b", "\f", "\x00", "\x01", "\x1f", "\x7f"],
    ["\u00e9", "\U0001F600", "\u2028", "\u2029", "\u0085", "\ufeff", "e\u0301", "\u4e2d\u6587"],
    {"k: v, w": "a:b", "[x]": "{y}", "": 0, "\\/": "/"},
)

# The wire-encoder probe corpus: every _PROBE class plus the scalar
# roots JSONEncoder.encode() answers without iterencode at all -- the
# reused C encoder takes the root through the same object (#249).
_PROBE_WIRE = _PROBE + ("a root", 7, 1.5, None, True)

# The reused _json C encoders, or (None, None) -- the JSONEncoder route.
# None = the loaded CPython has not been asked yet; the probe proves on
# THAT interpreter that one object spells every probe class exactly as
# the JSONEncoder does and refuses exactly what it refuses. A _json with
# another signature or another escape table keeps the stdlib route: the
# bytes never move (the trust-then-verify law the canonical probe below
# already rides).
_FAST_WIRE = None


def _probe_fast_wire():
    from json import encoder as _jenc

    make = getattr(_jenc, "c_make_encoder", None)
    encode_str = getattr(_jenc, "encode_basestring", None)
    if make is None or encode_str is None:
        return None, None
    try:
        pair = tuple(
            make(None, None, encode_str, None, key_sep, item_sep,
                 False, False, False)
            for key_sep, item_sep in ((":", ","), (": ", ", ")))
    except (TypeError, ValueError):  # another _json signature
        return None, None
    for fast, slow in ((pair[0], _WIRE_COMPACT), (pair[1], _WIRE_SPACED)):
        for value in _PROBE_WIRE:
            try:
                want = slow.encode(value)
            except (TypeError, ValueError, RecursionError):
                return None, None  # a probe class the stdlib refuses
            try:
                got = "".join(fast(value, 0))
            except Exception:  # noqa: BLE001 -- any refusal is a drift
                return None, None
            if got != want:
                return None, None
        try:
            slow.encode(object())  # the unencodable class raises
        except TypeError:
            pass
        except Exception:  # noqa: BLE001
            return None, None
        else:
            return None, None
        try:
            fast(object(), 0)
        except TypeError:
            pass
        except Exception:  # noqa: BLE001
            return None, None
        else:
            return None, None
    return pair


def wire_encode(obj, compact: bool = True) -> str:
    """The stdlib C encoder's wire for one Python value -- the dump
    route's floor, reached without constructing an encoder per call.
    Raises exactly what :meth:`json.JSONEncoder.encode` raises."""
    native = _NATIVE_WIRE
    if native is _UNPROBED:
        native = _probe_native_wire()
    if native is not None:
        pair = native(obj, compact)
        if pair is not None:
            return pair[0]
    return _wire_stdlib(obj, compact)


def _wire_stdlib(obj, compact: bool = True) -> str:
    """The stdlib C encoder's wire (the reused _json object, or the
    JSONEncoder when the probe found no usable C encoder)."""
    global _FAST_WIRE
    fast = _FAST_WIRE
    if fast is None:
        fast = _FAST_WIRE = _probe_fast_wire()
    enc = fast[0 if compact else 1]
    if enc is not None:
        return "".join(enc(obj, 0))
    return (_WIRE_COMPACT if compact else _WIRE_SPACED).encode(obj)


# The native wire encoder (yeptris._native.wire_encode / wire_encode_ex,
# #249): the same walk into ONE byte buffer instead of the _json chunk
# iterator, plus the dumps gate's facts in the same call (wire_encode_ex
# answers (wire, flags): bit0 a float value, bit1 nesting past the
# engine's 256-level walk bound, bit2 a map key whose wire content spans
# the 1024-char bound -- flags 0 means the engine route would hand back
# exactly these bytes). _UNPROBED until the loaded interpreter is asked;
# then the bound wire_encode_ex, or None when the extension predates it
# or drifts from the JSONEncoder's bytes.
_UNPROBED = object()
_NATIVE_WIRE = _UNPROBED


def _wire_flags(value) -> int:
    """The gate's facts for one probe value, computed independently of
    the extension: the bit set the native encoder must report."""
    flags = 0
    stack = [(value, 0)]
    while stack:
        v, depth = stack.pop()
        t = type(v)
        if t is float:
            flags |= 1
        elif t is dict:
            nd = depth + 1
            if nd > 256:
                flags |= 2
            for k, x in v.items():
                if len(_WIRE_COMPACT.encode(k).encode("utf-8")) - 2 >= 1023:  # the wire's escaped bytes
                    flags |= 4
                stack.append((x, nd))
        elif t is list or t is tuple:
            nd = depth + 1
            if nd > 256:
                flags |= 2
            for x in v:
                stack.append((x, nd))
    return flags


def _probe_native_wire():
    """Trust-then-verify ON THE LOADED INTERPRETER: the extension's wire
    encoder must spell every probe class -- both paddings, the scalar
    roots, escapes, controls, non-ASCII, floats, big ints, the depth and
    key-span bounds -- exactly as the JSONEncoder does, report the same
    gate facts, and answer None (the stdlib route) for the unencodable
    and coerced-key classes. A drift, or an extension without both
    doors, keeps the stdlib route and the bytes never move."""
    global _NATIVE_WIRE
    fn = getattr(_ext, "wire_encode", None) if _ext is not None else None
    ex = getattr(_ext, "wire_encode_ex", None) if _ext is not None else None
    ok = fn is not None and ex is not None
    if ok:
        nest256 = 1
        for _ in range(256):
            nest256 = [nest256]
        extra = (
            "\x00\x01\x1f\"\\", "\x7fé\U0001F600", -0.0, 1e-05, 1e16, 0.1, [0.5],
            {"f": -2.5}, {"a" * 3: [{"b": {}}, []]},
            [True, False, None, 0, -1, 2 ** 64, -(10 ** 40)], 2 ** 100,
            nest256, [nest256], {"k" * 1022: 1}, {"k" * 1023: 1},
            {"é" * 511: 1}, {"é" * 512: 1}, {"\n" * 511: 1}, {"\n" * 512: 1},
            {"a\n" * 300: 1}, "", {}, [], [""], {"": ""}, "\x00" * 700,
            {"a": "b" * 600}, {"q": {"r": {"s": [1, 2, 3]}}},
        )
        for compact, slow in ((True, _WIRE_COMPACT), (False, _WIRE_SPACED)):
            for value in _PROBE_WIRE + extra:
                want = slow.encode(value)
                if fn(value, compact) != want:
                    ok = False
                    break
                pair = ex(value, compact)
                if pair is None or pair[0] != want or pair[1] != _wire_flags(value):
                    ok = False
                    break
            if not ok:
                break
        if ok:
            for bad in (object(), {1: "a"}, {"a": {2: 3}}, {object(): 1},
                        float("nan"), float("inf"), [float("-inf")],
                        {"a": "\ud800"}, "\ud800", {"a": {1, 2}}, {"a": b"x"},
                        {1, 2}, [object()]):
                if fn(bad, True) is not None or ex(bad, True) is not None:
                    ok = False
                    break
    _NATIVE_WIRE = ex if ok else None
    return _NATIVE_WIRE


def _dumps_engine(obj, wire: str, compact: bool) -> str:
    """The engine round trip for an already-encoded wire; the entry walk
    owns whatever the engine refuses."""
    try:
        out = _engine_json(wire.encode("utf-8"), compact)
    except (ValueError, F.YeptrisError, AttributeError):
        out = None  # unencodable / refused: the entry walk decides
    if out is not None:
        return out
    return _walk_dumps(obj, compact)


def _dumps_slow(obj, compact: bool = True) -> str:
    """The stdlib-wire route of dumps (the pure-Python implementation,
    and the native entry's fallback for the trees outside its table)."""
    try:
        wire = _wire_stdlib(obj, compact)
    except (TypeError, ValueError, RecursionError):
        wire = None  # the entry walk owns the unsupported cases
    if wire is not None:
        if _wire_is_canonical(wire):
            return wire
        return _dumps_engine(obj, wire, compact)
    return _walk_dumps(obj, compact)


def dumps(obj, *, compact: bool = True) -> str:
    """Serialize a plain Python value as strict JSON (yeptris-py#138).

    Parity with the Ruby binding's ``Yeptris::JSON.dump``: the value
    reaches the C JSON writer as a document. ``compact`` (the default)
    matches Ruby's serialize_json_compact and stdlib json.dumps
    spacing; ``compact=False`` is the writer's padded form (``", "``
    between members, ``": "`` after keys -- stdlib json.dumps' own
    separators). Returns ``str`` without the writer's trailing newline.

    Only the JSON data model is encodable (dict/list/str/int/float/
    bool/None) -- exactly what :func:`loads` produces.

    The route (yeptris-py#145, #234, #249): the native wire encoder (or
    the stdlib C encoder behind it) produces the wire in one pass; when
    that wire already IS the canonical text (no float, within the
    engine's bounds -- the economy note at the encoders), it is the
    answer. Otherwise the engine re-parses it and the canonical writer
    emits the contract bytes (#141 quoting, #651 floats). Every case the
    route cannot represent -- sets, datetimes, NaN/Infinity, nesting
    past the engine's bound -- RAISES on the stdlib stage or fails the
    parse, and the route falls back to the entry-building walk,
    preserving the exact legacy behavior.
    """
    if F.JSON_SERIALIZE_AVAILABLE:
        native = _NATIVE_WIRE
        if native is _UNPROBED:
            native = _probe_native_wire()
        pair = native(obj, compact) if native is not None else None
        if pair is not None:
            wire, flags = pair
            if flags == 0:
                global _canonical
                can = _canonical
                if can is None:
                    can = _probe_canonical()
                    _canonical = can
                if can:
                    return wire
            return _dumps_engine(obj, wire, compact)
        return _dumps_slow(obj, compact)
    return _walk_dumps(obj, compact)


def _engine_json(wire: bytes, compact: bool):
    """The engine round trip: wire text in, the canonical JSON text
    out (the writer's trailing newline removed) -- None whenever the
    engine refuses it, which leaves the decision to the caller."""
    doc = F._lib.yeptris_parse_json(wire, len(wire), None)
    if not doc:
        return None
    try:
        length = F._sz(0)
        buf = F._lib.yeptris_serialize_json_ex(
            doc, ctypes.byref(length), 1 if compact else 0)
        out = F.read_owned(buf, length.value) if buf else None
    finally:
        F._lib.yeptris_document_free(doc)
    if out is None:
        return None
    return out[:-1].decode("utf-8") if out.endswith(b"\n") else out.decode("utf-8")


# None = not probed yet; a per-process verdict on the LOADED engine
_canonical = None


def _probe_canonical() -> bool:
    """Once per process: the canonical writer must emit exactly the
    stdlib wire, both paddings, for every non-float class. False
    disables the fast path -- the bytes then stay the engine's."""
    for compact, encoder in ((True, _WIRE_COMPACT), (False, _WIRE_SPACED)):
        for value in _PROBE:
            wire = encoder.encode(value)
            try:
                if _engine_json(wire.encode("utf-8"), compact) != wire:
                    return False
            except (F.YeptrisError, AttributeError, ValueError):
                return False
    return True


def _has_float(data: bytes) -> bool:
    """The strict tape's own classification: a FLOAT record is exactly
    a number token with a fraction or an exponent -- in a stdlib wire,
    exactly a Python float. A wire the tape refuses (nesting past its
    bound) reads as float-bearing: it is not this route's to answer."""
    lib = F._lib
    tape = F._JsonTape()
    if (lib.yeptris_parse_json_tape(data, len(data), ctypes.byref(tape)) != F.OK
            or lib.yeptris_tape_columns(ctypes.byref(tape)) != 0):
        lib.yeptris_tape_free(ctypes.byref(tape))
        return True
    try:
        # the kind column may be materialized lazily from the records:
        # yeptris_tape_columns is the contract's one precondition
        return _TAPE_FLOAT in ctypes.string_at(tape.kinds, tape.count)
    finally:
        lib.yeptris_tape_free(ctypes.byref(tape))


def _refused_key(data: bytes) -> bool:
    """A simple key the engine's parse refuses? Precondition: no escape
    in ``data``, so every quote delimits one literal."""
    find = data.find
    n = len(data)
    w = 0
    edge = 0     # the quotes before `edge` number `parity`, modulo 2
    parity = 0
    while w < n:
        if find(b'"', w, w + _WINDOW) >= 0:
            w += _WINDOW
            continue
        # a quote-free run. It lies inside one literal only when the
        # quote before it OPENED one (an odd quote): a run of bare
        # structure between two literals -- a long numeric array -- is
        # quote-free too. The count walks each byte once at most.
        close = find(b'"', w + _WINDOW)
        opening = data.rfind(b'"', 0, w)
        if opening >= 0:
            parity ^= data.count(b'"', edge, opening + 1) & 1
            edge = opening + 1
        if parity:
            if close < 0:
                return True  # a literal that never closes: the route decides
            if close - opening >= _KEY_SPAN and data[close + 1:close + 2] == b":":
                return True
        if close < 0:
            break
        w = (close + _WINDOW) // _WINDOW * _WINDOW  # past the run
    return False


def _engine_accepts(data: bytes) -> bool:
    """The lenient tape's verdict: the strict walk's structural checks
    plus the simple-key bound's own."""
    if not data.isascii():
        data = data.translate(_SHADOW)
    lib = F._lib
    tape = F._JsonTape()
    st = lib.yeptris_parse_json_tape_lenient(data, len(data), ctypes.byref(tape))
    lib.yeptris_tape_free(ctypes.byref(tape))
    return st == F.OK


def _wire_is_canonical(wire: str) -> bool:
    """True when the engine's route would hand back this exact text."""
    global _canonical
    if _canonical is None:
        _canonical = _probe_canonical()
    if not _canonical:
        return False
    small = len(wire) <= _SMALL_WIRE
    if small:
        if not wire.isascii():
            try:
                wire.encode("utf-8")  # a lone surrogate is not text
            except UnicodeEncodeError:
                return False
        if not ("." in wire and _RX_FRACTION.search(wire)
                or "e-" in wire or "e+" in wire):
            return True
    if not F.TAPE_AVAILABLE:
        return False  # no exact float oracle: the engine route decides
    try:
        data = wire.encode("utf-8")
    except UnicodeEncodeError:
        return False  # a lone surrogate: the entry walk raises it
    if not small:
        if b"\\" not in data:
            if _refused_key(data):
                return False
        elif not _engine_accepts(data):
            return False
    return not _has_float(data)


def _walk_dumps(obj, compact: bool) -> str:
    """The entry-building walk: the original dumps route (still the
    CBOR dumper's builder)."""
    if not F.JSON_SERIALIZE_AVAILABLE:
        # older vendored engine without the JSON writer: the stdlib
        # compact form is byte-compatible for the JSON data model
        if compact:
            return _stdlib_json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        return _stdlib_json.dumps(obj, indent=2, ensure_ascii=False)

    from . import _dumper
    # every str rides double-quoted (the Ruby dump's law): a quoted
    # scalar never resolves, so no resolvable-shaped string re-shapes
    doc = _dumper.build_document(obj, sort_keys=False, quote_strings=True)
    try:
        length = F._sz(0)
        buf = F._lib.yeptris_serialize_json_ex(doc, ctypes.byref(length),
                                               1 if compact else 0)
        if not buf:
            msg, _line, _col = F.last_error()
            raise F.YeptrisError(msg or "json serialize failed")
        out = F.read_owned(buf, length.value)
    finally:
        F._lib.yeptris_document_free(doc)
    if out.endswith(b"\n"):
        out = out[:-1]
    return out.decode("utf-8")


def dump(obj, fp, *, compact: bool = True) -> str:
    """dumps() into a text file object (stdlib json.dump parity)."""
    s = dumps(obj, compact=compact)
    fp.write(s)
    return s


# --- typed decode: the Struct-shaped lane (#269) -------------------------
#
# msgspec-Struct-shaped typed decoding: a declared record decodes straight
# into its slots. JSON keys match the declared field names in bytes (no
# key str objects, no intermediate dicts, no hashing) and values convert
# to the declared types on arrival (ext/yeptris_native.c's typed walk --
# the same grammar as loads()). Without the extension a Python fallback
# over loads() keeps the contract.


class ValidationError(ValueError):
    """A JSON value does not match the declared typed schema.

    Carries ``.pos`` (byte offset of the offending value) and ``.doc``
    (the input text). Distinct from the package-level YAML schema
    ``yeptris.ValidationError``; this one belongs to ``yeptris.json``'s
    typed decode lane.
    """

    def __init__(self, message, pos=None, doc=None):
        super().__init__(message)
        self.pos = pos
        self.doc = doc


_UNSET = object()


def _module_globals(cls) -> dict:
    """The defining module's namespace + builtins (an empty mapping with
    builtins when the module is not in sys.modules — an exec'd class or
    one built by a factory)."""
    mod = sys.modules.get(getattr(cls, "__module__", "") or "")
    ns = dict(getattr(mod, "__dict__", {}) or {})
    if "__builtins__" not in ns:
        ns["__builtins__"] = __builtins__
    return ns


def _resolve_forward(tp, ns):
    """Resolve a ForwardRef left inside a container (``Optional["Pref"]``
    evaluated while its module was missing) and rebuild the container."""
    if isinstance(tp, _typing.ForwardRef):
        try:
            return eval(tp.__forward_arg__, ns, ns)  # noqa: S307 -- annotation text
        except Exception:  # noqa: BLE001
            return tp
    origin = _typing.get_origin(tp)
    args = _typing.get_args(tp)
    if origin is None or not args:
        return tp
    new = tuple(_resolve_forward(a, ns) for a in args)
    if new == args:
        return tp
    if origin is list:
        return list[new[0]]
    if origin is dict:
        return dict[new[0], new[1]] if len(new) == 2 else dict
    if origin in _UNION_ORIGINS:
        try:
            return _typing.Union[new]
        except Exception:  # noqa: BLE001
            return tp
    return tp


def _eval_annotation(tp, base):
    """One annotation value, with string forms evaluated in the defining
    class's module globals + builtins and the class's own namespace."""
    if not isinstance(tp, str):
        return tp
    ns = _module_globals(base)
    ns.update(vars(base))
    try:
        return _resolve_forward(eval(tp, ns, ns), ns)  # noqa: S307 -- annotation text
    except Exception:  # noqa: BLE001 -- a forward ref not resolvable here
        return tp


def _class_hints(cls) -> dict:
    """Resolved field annotations of a Struct class.

    typing.get_type_hints merges bases and evaluates string annotations
    (`from __future__ import annotations`, PEP 649). It raises when the
    defining module is not in sys.modules (Python 3.9 looks
    cls.__module__ up by name — an exec'd class or a factory-built one)
    or when a forward ref is local-scope; the fallbacks evaluate the
    strings against the defining class's module globals + builtins.
    """
    try:
        return _typing.get_type_hints(cls)
    except Exception:  # noqa: BLE001 -- missing module / local forward ref
        pass
    try:
        return _typing.get_type_hints(
            cls, globalns=_module_globals(cls), localns=dict(vars(cls))
        )
    except Exception:  # noqa: BLE001 -- a base class from another module
        pass
    hints = {}
    for base in reversed(cls.__mro__):
        ann = getattr(base, "__annotations__", None) or {}
        if not isinstance(ann, dict):
            try:
                ann = dict(ann)
            except Exception:  # noqa: BLE001
                ann = {}
        for f, tp in ann.items():
            hints[f] = _eval_annotation(tp, base)
    return hints


def _ns_annotations(ns) -> dict:
    """The class body's annotations, read from the namespace before
    ``type.__new__`` runs. Python 3.14 makes class annotations lazy
    (PEP 649): the namespace then carries ``__annotate_func__`` instead
    of ``__annotations__``. FORWARDREF never raises on names that do
    not exist yet (only the field names are needed here; types resolve
    at schema compile)."""
    ann = ns.get("__annotations__")
    if ann is not None:
        return dict(ann)
    af = ns.get("__annotate_func__")
    if af is None:
        return {}
    try:
        from annotationlib import Format

        return dict(af(int(Format.FORWARDREF)))
    except Exception:  # noqa: BLE001 -- 3.13- style annotate callable
        try:
            return dict(af(1))
        except Exception:  # noqa: BLE001
            return {}


class _StructMeta(type):
    def __new__(mcls, name, bases, ns):
        ann = _ns_annotations(ns)
        inherited = []
        defaults = {}
        for base in reversed(bases):
            for f in getattr(base, "__fields__", ()):
                if f not in inherited:
                    inherited.append(f)
                if f in getattr(base, "__struct_defaults__", {}):
                    defaults[f] = base.__struct_defaults__[f]
        own = [f for f in ann if f not in inherited]
        for f in inherited + own:
            if f in ns:
                defaults[f] = ns.pop(f)
        slots = ns.get("__slots__")
        if slots is None:
            ns["__slots__"] = tuple(own)
        elif isinstance(slots, (tuple, list)):
            # explicit slots: the declared fields still ride the class's own slots
            ns["__slots__"] = tuple(slots) + tuple(f for f in own if f not in slots)
        cls = super().__new__(mcls, name, bases, ns)
        cls.__fields__ = tuple(inherited + own)
        cls.__struct_defaults__ = defaults
        cls.__schema__ = None
        return cls


class Struct(metaclass=_StructMeta):
    """Base class for declared typed records (:func:`decode`).

    Fields are class annotations; instances store them in slots (no
    per-instance ``__dict__``). A field with an assigned value is
    optional and takes that default when absent from the JSON::

        class User(Struct):
            id: int
            name: str
            tags: list[str] = []

    Decode with ``decode(data, type=User)`` or ``Decoder(User).decode(data)``.
    """

    __slots__ = ()
    __fields__ = ()
    __struct_defaults__ = {}
    __schema__ = None

    def __init__(self, *args, **kwargs):
        fields = self.__fields__
        if len(args) > len(fields):
            raise TypeError(f"{type(self).__name__}() takes at most {len(fields)} arguments")
        for f, v in zip(fields, args):
            setattr(self, f, v)
        for k, v in kwargs.items():
            if k not in fields:
                raise TypeError(f"{type(self).__name__}() got an unexpected field {k!r}")
            setattr(self, k, v)
        for f in fields:
            try:
                getattr(self, f)
            except AttributeError:
                if f in self.__struct_defaults__:
                    setattr(self, f, self.__struct_defaults__[f])
                else:
                    raise TypeError(
                        f"{type(self).__name__}() missing required field {f!r}"
                    ) from None

    def __repr__(self):
        body = ", ".join(f"{f}={getattr(self, f, _UNSET)!r}" for f in self.__fields__)
        return f"{type(self).__name__}({body})"

    def __eq__(self, other):
        if type(self) is not type(other):
            return NotImplemented
        return all(
            getattr(self, f, _UNSET) == getattr(other, f, _UNSET) for f in self.__fields__
        )

    __hash__ = None


# schema descriptor kinds -- the enum in ext/yeptris_native.c (sk_kind)
_SK_ANY, _SK_NONE, _SK_BOOL, _SK_INT, _SK_FLOAT, _SK_STR, _SK_LIST, _SK_DICT, _SK_STRUCT = range(9)
_SK_NULLABLE = 9

_UNION_ORIGINS = (_typing.Union,)
try:  # PEP 604 `X | None` (3.10+)
    import types as _types

    if hasattr(_types, "UnionType"):
        _UNION_ORIGINS += (_types.UnionType,)
except ImportError:  # pragma: no cover
    pass


def _schema_spec(tp, seen=None):
    """The descriptor both schema compilers read: a nested tuple of
    (kind, ...) mirroring sk_kind in the extension."""
    if tp is _typing.Any or tp is object:
        return (_SK_ANY,)
    if tp is None or tp is type(None):
        return (_SK_NONE,)
    if tp is bool:
        return (_SK_BOOL,)
    if tp is int:
        return (_SK_INT,)
    if tp is float:
        return (_SK_FLOAT,)
    if tp is str:
        return (_SK_STR,)
    if isinstance(tp, type) and issubclass(tp, Struct):
        if seen is None:
            seen = set()
        if tp in seen:
            raise TypeError(f"recursive Struct type {tp.__name__!r} is not supported")
        seen = seen | {tp}
        return (_SK_STRUCT, tp, _struct_field_specs(tp, seen))
    if tp is list:
        return (_SK_LIST, (_SK_ANY,))
    if tp is dict:
        return (_SK_DICT, (_SK_ANY,))
    origin = _typing.get_origin(tp)
    if origin is list:
        args = _typing.get_args(tp)
        return (_SK_LIST, _schema_spec(args[0] if args else _typing.Any, seen))
    if origin is dict:
        args = _typing.get_args(tp)
        if not args:
            return (_SK_DICT, (_SK_ANY,))
        if args[0] is not str:
            raise TypeError(f"typed dict keys must be str, got {args[0]!r}")
        val = args[1] if len(args) > 1 else _typing.Any
        return (_SK_DICT, _schema_spec(val, seen))
    if origin in _UNION_ORIGINS:
        args = _typing.get_args(tp)
        rest = [a for a in args if a is not type(None)]
        if len(rest) != 1 or len(rest) == len(args):
            raise TypeError(f"unsupported union {tp!r} (only T | None is typed)")
        return (_SK_NULLABLE, _schema_spec(rest[0], seen))
    raise TypeError(f"unsupported field type {tp!r}")


def _struct_field_specs(cls, seen):
    hints = _class_hints(cls)
    out = []
    for f in cls.__fields__:
        tp = hints.get(f, _typing.Any)
        if isinstance(tp, str):
            raise TypeError(f"unresolved annotation {tp!r} for {cls.__name__}.{f}")
        spec = _schema_spec(tp, seen)
        if f in cls.__struct_defaults__:
            out.append((f, spec, cls.__struct_defaults__[f]))
        else:
            out.append((f, spec))
    return tuple(out)


# (spec, native schema) per declared type; Struct classes cache on the
# class (__schema__) so repeated decode() calls skip the compile.
_SCHEMA_CACHE: dict = {}


def _schema_for(tp):
    if isinstance(tp, type) and issubclass(tp, Struct):
        cached = tp.__schema__
        if cached is not None:
            return cached
        spec = _schema_spec(tp)
        entry = (spec, _build_schema(spec))
        tp.__schema__ = entry
        return entry
    try:
        return _SCHEMA_CACHE[tp]
    except KeyError:
        pass
    except TypeError:  # unhashable type expression: compile without caching
        spec = _schema_spec(tp)
        return (spec, _build_schema(spec))
    spec = _schema_spec(tp)
    entry = (spec, _build_schema(spec))
    if len(_SCHEMA_CACHE) > 512:
        _SCHEMA_CACHE.clear()
    _SCHEMA_CACHE[tp] = entry
    return entry


def _build_schema(spec):
    fn = getattr(_ext, "compile_schema", None) if _ext is not None else None
    return fn(spec) if fn is not None else None


_PY_NAMES = {
    int: "int",
    float: "float",
    str: "str",
    bool: "bool",
    list: "list",
    dict: "dict",
    type(None): "null",
}


def _pyname(value) -> str:
    return _PY_NAMES.get(type(value), type(value).__name__)


def _decode_py(value, spec, path="$"):
    """The no-extension fallback: coerce a loads() tree against a spec."""
    kind = spec[0]
    if kind == _SK_ANY:
        return value
    if kind == _SK_NULLABLE:
        return None if value is None else _decode_py(value, spec[1], path)
    if kind == _SK_NONE:
        if value is not None:
            raise ValidationError(f"expected null, got {_pyname(value)} - at {path}", 0)
        return None
    if kind == _SK_BOOL:
        if type(value) is not bool:
            raise ValidationError(f"expected bool, got {_pyname(value)} - at {path}", 0)
        return value
    if kind == _SK_INT:
        if type(value) is not int:
            raise ValidationError(f"expected int, got {_pyname(value)} - at {path}", 0)
        return value
    if kind == _SK_FLOAT:
        if type(value) is float:
            return value
        if type(value) is int:
            try:
                return float(value)
            except OverflowError:
                raise ValidationError(
                    f"expected float, got an int beyond float range - at {path}", 0
                ) from None
        raise ValidationError(f"expected float, got {_pyname(value)} - at {path}", 0)
    if kind == _SK_STR:
        if type(value) is not str:
            raise ValidationError(f"expected str, got {_pyname(value)} - at {path}", 0)
        return value
    if kind == _SK_LIST:
        if type(value) is not list:
            raise ValidationError(f"expected list, got {_pyname(value)} - at {path}", 0)
        return [_decode_py(v, spec[1], f"{path}[{i}]") for i, v in enumerate(value)]
    if kind == _SK_DICT:
        if type(value) is not dict:
            raise ValidationError(f"expected dict, got {_pyname(value)} - at {path}", 0)
        return {k: _decode_py(v, spec[1], f"{path}.{k}") for k, v in value.items()}
    if kind == _SK_STRUCT:
        cls, fields = spec[1], spec[2]
        if type(value) is not dict:
            raise ValidationError(f"expected object, got {_pyname(value)} - at {path}", 0)
        obj = cls.__new__(cls)
        for fname, fspec, *default in fields:
            if fname in value:
                val = _decode_py(value[fname], fspec, f"{path}.{fname}")
            elif default:
                val = default[0]
            else:
                raise ValidationError(f"missing required field {fname!r} - at {path}", 0)
            setattr(obj, fname, val)
        return obj
    raise TypeError(f"bad schema node {spec!r}")


def decode(data, type=_typing.Any):  # noqa: A002 -- msgspec's keyword name
    """Decode JSON into a declared type (Struct-shaped typed decode, #269).

    ``type`` is a :class:`Struct` subclass, ``list[T]``, ``dict[str, T]``,
    ``int``/``float``/``str``/``bool``/``None``, ``Optional[T]`` or
    :data:`typing.Any` (the untyped :func:`loads`). Unknown object fields
    are ignored; a value that does not match the declared type raises
    :class:`ValidationError`; malformed JSON raises ``json.JSONDecodeError``.
    """
    if type is _typing.Any:
        return loads(data)
    spec, native = _schema_for(type)
    if native is not None and _ext is not None:
        return _ext.json_typed_decode(data, native)
    return _decode_py(loads(data), spec)


class Decoder:
    """A reusable typed decoder: the schema compiles once.

    ``Decoder(User).decode(data)`` serves the NDJSON / large-payload lane
    (``decode(data, type=User)`` re-reads the cached schema per call).
    With the extension built, ``decode`` IS a C METH_O callable bound to
    the compiled schema -- no Python frame per document.
    """

    __slots__ = ("type", "_spec", "_native", "decode")

    def __init__(self, type=_typing.Any):  # noqa: A002
        self.type = type
        if type is _typing.Any:
            self._spec, self._native = (_SK_ANY,), None
            self.decode = loads
            return
        self._spec, self._native = _schema_for(type)
        bound = getattr(_ext, "typed_decoder", None) if _ext is not None else None
        if self._native is not None and bound is not None:
            self.decode = bound(self._native)
        else:
            spec = self._spec
            self.decode = lambda data, _s=spec: _decode_py(loads(data), _s)  # noqa: E731


# The bound C entries (#249): when the extension carries them, the
# module's loads/dumps ARE the C functions -- no Python frame on the
# hot path. The extension calls back into this module (registered
# below) for the hook form, the stdlib route, the engine round trip
# and the probes.
if (_ext is not None and getattr(_ext, "json_loads", None) is not None
        and getattr(_ext, "json_dumps", None) is not None):
    _ext._set_json_module(sys.modules[__name__])
    loads = _ext.json_loads
    dumps = _ext.json_dumps
