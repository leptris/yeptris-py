# frozen from the TODO.cbor/04 surface: the Python face of the CBOR
# (RFC 8949) codec. Both directions ride the native codec when the
# extension carries it (yeptris._native.cbor_load / cbor_dump, #249:
# the direct CBOR<->Python walk), and the wire route or the document
# walk behind it for everything the native subset declines (yeptris#1770:
# the per-value FFI walk priced the face 13.5x behind cbor2 on parse /
# 7.8x on write, while the engine calls measured 2.5-3ms of the 18/23ms
# totals — the walk dominated):
#
#   load: ONE engine decode (the STRICT profile doubles as the typed-
#   key gate: a map with non-text keys can never take the route) + ONE
#   compact JSON render + stdlib json.loads (its C scanner). Measured
#   8.7x on the serialbench medium fixture, 1.5x behind cbor2 (was
#   12.9x). On C v0.6.99+ the STRICT profile IS the whole typed-key
#   gate (it rejects non-text keys outright, yeptris#1773), so the
#   render needs no scans of its own -- probed on the loaded engine,
#   once per process (#249); older engines keep them.
#
#   dump: a plain-tree gate (every dict key str) + the shared stdlib
#   wire encoder (yeptris.json.wire_encode: its C encoder, reused) +
#   yeptris_parse_json + the C encoder. Measured 3.8x, 1.7x behind
#   cbor2.dumps (was 6.4x). The gate is load-bearing: the encoder
#   silently coerces int/float/bool/None keys to text, and those must
#   keep riding the document walk, which types them.
#
# Both routes fall back to the original document walk — decode to the
# YAML serialization (the same DOM, so semantics match) and the
# build-document + encode pair — on anything they cannot represent
# exactly. The routes are performance-only for every input the walk
# pins, and fix two walk fidelity quirks the json wire cannot express
# (pinned in tests/test_cbor.py): a float whose repr carries no dot
# ("5e-324") and a str shaped like a single-letter psych bool word
# ("y", "n" — as a key or a value) both encoded as CBOR bools or text
# through the compat-11 resolver — all round-trip correctly on the
# wire route. A map keyed on CBOR true/false/null NEVER enters the
# wire route (its key would ride the json wire as text; the route
# declines the item when the render carries those key forms).

from __future__ import annotations

import ctypes
import json as _json

from . import _dumper
from . import _ffi as F
from .json import wire_encode as _wire_json

# the native codec (yeptris._native.cbor_load / cbor_dump, #249): the
# direct CBOR->Python / Python->CBOR walk; DECLINE hands anything outside
# its subset to the routes below
try:
    from . import _native as _ext
except ImportError:
    _ext = None
if _ext is not None and (getattr(_ext, "cbor_load", None) is None or
                         getattr(_ext, "cbor_dump", None) is None):
    _ext = None
_DECLINE = _ext.DECLINE if _ext is not None else None

STRICT = 1  # decode: reject non-minimal length arguments
CANONICAL = 2  # encode: RFC 8949 s4.2.1 core deterministic profile

__all__ = ["STRICT", "CANONICAL", "available", "load", "load_all", "dump", "dump_all"]

_JOIN = "".join
_FALLBACK = object()  # the wire route's "ride the walk" answer
_DEEP_ERRORS = (TypeError, ValueError, RecursionError)


def available() -> bool:
    return bool(F.CBOR_AVAILABLE)


def _require() -> None:
    if not F.CBOR_AVAILABLE:
        raise F.YeptrisError("the vendored libyeptris has no CBOR support")


def _all_text_keys(value) -> bool:
    """True when every dict in the tree keys on exactly str — the
    contract the json wire can carry. json.dumps COERCES any other key
    type to its text form (int 5 becomes "5"), which would silently
    re-shape the CBOR; those trees keep the document walk (which types
    the keys). One C call per dict (str.join raises TypeError on the
    first non-str key); the walk itself touches containers only.
    (str subclasses pass the join and ride the route — the walk
    rejects them; the json dumps route has always accepted the same
    class of extra inputs, yeptris-py#145.)
    The pop bound is the cycle guard: a self-referencing container
    never drains the stack, and the walk owns its verdict (the depth
    cap's EmitterError) — a legitimate tree pops each value once, so
    the bound is orders of magnitude past anything real."""
    stack = [value]
    pop = stack.pop
    push = stack.extend
    budget = 1_000_000
    while stack:
        v = pop()
        budget -= 1
        if budget < 0:
            return False  # a cyclic tree: the walk's depth cap owns it
        t = type(v)
        if t is dict:
            try:
                _JOIN(v.keys())
            except TypeError:
                return False
            push(v.values())
        elif t is list or t is tuple:
            push(v)
    return True


def _wire_text_key(raw: bytes) -> bool:
    """True when a decoded render carries a bool/null KEY as text —
    the json wire cannot type keys, so those trees keep the document
    walk (the single face's gate, shared with the sequence face: a
    null key rendered as "null" and re-scanned would come back as the
    TEXT key 'null', the coercion the route exists to prevent)."""
    return b'"true":' in raw or b'"false":' in raw or b'"null":' in raw


# None = not probed yet: does the LOADED engine's STRICT profile reject
# non-text map keys? C v0.6.99 (yeptris#1773) made it reject bool, null,
# int, float and byte-string keys outright, so a STRICT decode can never
# hand back a tree whose render carries a coerced key -- and a TEXT key
# that happens to be spelled "true"/"null" is legitimate CBOR the wire
# route materializes exactly. The three whole-render scans above then
# decide nothing, and they cost 11-12% of the parse lane on the audit's
# 103 B / 146 KB / 1.8 MB items (#249). Older engines keep them.
_strict_text_keys = None


def _strict_text_key_profile() -> bool:
    global _strict_text_keys
    if _strict_text_keys is None:
        lib = F._lib
        verdict = True
        for item in (b"\xa1\xf5\x01", b"\xa1\xf4\x01", b"\xa1\xf6\x01",
                     b"\xa1\x01\x02", b"\xa1\x41\x01\x02"):
            st = ctypes.c_int(0)
            doc = lib.yeptris_cbor_decode(item, len(item), STRICT, ctypes.byref(st))
            if doc:  # this engine admits a non-text key: the gate stays
                lib.yeptris_document_free(doc)
                verdict = False
                break
        _strict_text_keys = verdict
    return _strict_text_keys


def _json_item(data):
    """The wire route for one data item: STRICT decode (the minimal-
    length + text-key profile — exactly the trees the json round-trip
    can materialize identically), the compact JSON render, stdlib's C
    scan. Returns _FALLBACK when any stage declines: typed keys (the
    STRICT verdict — it rejects int/float/bstr keys; the bool/null
    keys it still accepts render as "true"/"false"/"null" text on the
    wire, so their presence on the wire declines the item), non-finite
    floats (the render writes them bare; json.loads raises ValueError),
    or byte strings carrying non-UTF-8 bytes (both routes raise
    UnicodeDecodeError — the wire route at the loads, the walk at the
    YAML text decode)."""
    st = ctypes.c_int(0)
    doc = F._lib.yeptris_cbor_decode(data, len(data), STRICT, ctypes.byref(st))
    if not doc:
        return _FALLBACK
    try:
        length = F._sz(0)
        out = F._lib.yeptris_serialize_json_ex(doc, ctypes.byref(length), 1)
        if not out:
            return _FALLBACK
        raw = F.read_owned(out, length.value)
    finally:
        F._lib.yeptris_document_free(doc)
    if not _strict_text_key_profile() and _wire_text_key(raw):
        return _FALLBACK  # a bool/null key rides the wire as text — the walk types it
    try:
        return _json.loads(raw)
    except (ValueError, RecursionError):
        return _FALLBACK


def _yaml_item(doc):
    """The walk's materializer for one decoded document: the YAML
    serialization re-parsed through the compat-11 loader (the original
    route, byte-for-byte)."""
    length = F._sz(0)
    out = F._lib.yeptris_serialize(doc, ctypes.byref(length))
    if not out:
        raise F.YeptrisError("serialize failed")
    text = F.read_owned(out, length.value).decode("utf-8")
    from . import yaml as _yaml  # the compat_11 materializer

    return _yaml.load(text)


def _decode_doc(data: bytes, strict: bool):
    st = ctypes.c_int(0)
    doc = F._lib.yeptris_cbor_decode(data, len(data), STRICT if strict else 0, ctypes.byref(st))
    if not doc:
        msg, _line, _col = F.last_error()
        raise F.ParseError(msg)
    return doc


def load(data, strict: bool = False):
    """Decode ONE CBOR data item into Python (the JSON data model)."""
    _require()
    data = data if isinstance(data, (bytes, bytearray)) else bytes(data)
    if _ext is not None:
        # the native codec answers the STRICT profile's JSON-compatible
        # subset directly; anything else (typed keys, byte strings,
        # tags, indefinite lengths, non-finite floats, non-minimal
        # heads, integer-width edges) rides the routes below unchanged
        item = _ext.cbor_load(data if type(data) is bytes else bytes(data))
        if item is not _DECLINE:
            return item
    if F.JSON_SERIALIZE_AVAILABLE:
        item = _json_item(data)
        if item is not _FALLBACK:
            return item
    doc = _decode_doc(data, strict)
    try:
        return _yaml_item(doc)
    finally:
        F._lib.yeptris_document_free(doc)


def load_all(data, strict: bool = False) -> list:
    """Decode a CBOR Sequence (RFC 8742): every item, in order."""
    _require()
    data = data if isinstance(data, (bytes, bytearray)) else bytes(data)
    items: list = []
    pending: list = []

    cb_type = getattr(F, "_CBOR_ITEM_CB", None)
    if cb_type is None:
        raise F.YeptrisError("the vendored libyeptris has no CBOR support")

    # the single face's typed-key gate, on the sequence face too: a
    # bool/null key rides the render as text and json.loads would
    # answer the TEXT key ('null' — py#220's sequence face); those
    # items keep the walk. The STRICT profile rejects non-text keys
    # outright on C v0.6.99+ (yeptris#1773), so under `strict=True`
    # such an engine needs no gate at all -- the lenient decode and
    # older engines do.
    typed_gate = not (strict and _strict_text_key_profile())

    @cb_type
    def _cb(_ctx, item, _index):
        try:
            if F.JSON_SERIALIZE_AVAILABLE:
                length = F._sz(0)
                out = F._lib.yeptris_serialize_json_ex(item, ctypes.byref(length), 1)
                if out:
                    raw = F.read_owned(out, length.value)
                    if not typed_gate or not _wire_text_key(raw):
                        try:
                            items.append(_json.loads(raw))
                            return 0
                        except (ValueError, RecursionError):
                            pass  # bare inf/nan wire: ride the walk
            items.append(_yaml_item(item))
        except Exception as e:  # noqa: BLE001 — aborts the C iteration
            pending.append(e)
            return 1
        return 0

    st = F._lib.yeptris_cbor_decode_sequence(
        data, len(data), STRICT if strict else 0, _cb, None, None
    )
    if pending:
        raise pending[0]
    if st == 0 and data:
        msg, _line, _col = F.last_error()
        raise F.ParseError(msg)
    return items


def _encode_wire(value: bytes, canonical: bool):
    """The wire route's encode half: the json wire re-parsed by the
    engine and handed to the C encoder. `value` is the dumps bytes;
    returns the CBOR bytes or None (the caller rides the walk)."""
    doc = F._lib.yeptris_parse_json(value, len(value), None)
    if not doc:
        return None
    try:
        length = F._sz(0)
        buf = F._lib.yeptris_cbor_encode(
            doc, CANONICAL if canonical else 0, ctypes.byref(length))
        if not buf:
            return None
        return F.read_owned(buf, length.value)
    finally:
        F._lib.yeptris_document_free(doc)


def dump(value, *, canonical: bool = True) -> bytes:
    """Encode one Python value as a single CBOR item (canonical by
    default: minimal lengths, definite lengths, bytewise-sorted keys)."""
    _require()
    if _ext is not None:
        # the native encoder walks the plain tree directly (minimal
        # heads, preferred floats, canonical key ordering, the simple
        # diagnostic words); typed keys, exotic classes, non-finite
        # floats and the integer-width edges ride the routes below
        out = _ext.cbor_dump(value, canonical)
        if out is not _DECLINE:
            return out
    if F.JSON_SERIALIZE_AVAILABLE and _all_text_keys(value):
        try:
            # the shared stdlib-wire encoder (yeptris-py#249): json.dumps
            # built a JSONEncoder per call AND its C encoder per call --
            # a fifth of a small item's whole dump
            wire = _wire_json(value).encode("utf-8")
        except _DEEP_ERRORS:
            wire = None  # datetime/bytes/set/circular/deep: the walk owns them
        if wire is not None:
            out = _encode_wire(wire, canonical)
            if out is not None:
                return out
    # the build walk's key order IS the document's pair order: sorted
    # for canonical, the dict's insertion order otherwise
    doc = _dumper.build_document(
        value, sort_keys=canonical, schema=F.SCHEMA_11_COMPAT
    )
    try:
        length = F._sz(0)
        buf = F._lib.yeptris_cbor_encode(doc, CANONICAL if canonical else 0, ctypes.byref(length))
        if not buf:
            msg, _line, _col = F.last_error()
            raise F.YeptrisError(msg or "cbor encode failed")
        return F.read_owned(buf, length.value)
    finally:
        F._lib.yeptris_document_free(doc)


def dump_all(values, *, canonical: bool = True) -> bytes:
    """Encode Python values as a CBOR Sequence (RFC 8742).

    The sequence is the CONCATENATION of its items (the engine's own
    sequence law), so each item rides dump()'s routes — the wire route
    where the tree is plain, the document walk otherwise — and the
    encodings concatenate."""
    _require()
    return b"".join(dump(v, canonical=canonical) for v in values)
