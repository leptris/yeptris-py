"""Bulk-drain loader: events to Python values.

One drain (records + arena read once), then a pure-Python walk over
the unpacked record array — no per-event FFI calls. Typing comes
from the C resolver's tag_id (the typing SSOT); the conversion
functions below mirror PyYAML's SafeLoader constructors exactly
(float sexagesimal folds reversed digits; timestamps carry their
offset as tzinfo; merge keys are resolver-driven, so a quoted '<<'
is a literal key).
"""

from __future__ import annotations

import ctypes
import datetime as _dt
import io
import struct
import re
from typing import Any, AsyncIterator

from . import _ffi as F
from ._stream import DEFAULT_CHUNK as _DEFAULT_CHUNK
from ._stream import StreamLike, achunks
from .events import Feed

_RECORD = F._RECORD

_BOOL_TRUE = {"yes", "true", "on"}
_BOOL_FALSE = {"no", "false", "off"}

# The "no key pending" sentinel for the collection walks: None is a
# LEGITIMATE key (a null scalar in the key slot — YAML `~: 1`, or the
# CBOR `a1f601` pair), so the walks must never test `is None` against
# the pending-key slot (issue #220: the collision dropped the pair and
# the map closed empty).
_NO_KEY = object()

_INT_DEC = re.compile(r"^[-+]?(0|[1-9][0-9_]*)$")
_INT_HEX = re.compile(r"^[-+]?0x[0-9a-fA-F_]+$")
_INT_OCT = re.compile(r"^[-+]?0[0-7_]+$")
# the 1.2 core resolver's octal (0o7): the engine tags it int under
# SCHEMA_12_CORE; the compat surface never sees the 0o shape
_INT_OCT_12 = re.compile(r"^[-+]?0o[0-7]+$")
_INT_BIN = re.compile(r"^[-+]?0b[01_]+$")
_INT_SEXAGESIMAL = re.compile(r"^[-+]?[1-9][0-9_]*(:[0-5]?[0-9])+$")

# PyYAML's float resolver: the dot is required and the exponent
# carries a mandatory sign — "1e3" is a STRING
_FLOAT = re.compile(
    r"^[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?$"
    r"|^\.[0-9_]+(?:[eE][-+][0-9]+)?$"
    r"|^[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*$"
)
_FLOAT_INF = re.compile(r"^[-+]?\.(?:inf|Inf|INF)$")
_FLOAT_NAN = re.compile(r"^\.(?:nan|NaN|NAN)$")

# PyYAML's timestamp regexp (SafeConstructor.timestamp_regexp)
_TIMESTAMP = re.compile(
    r"""^(?P<year>[0-9][0-9][0-9][0-9])
        -(?P<month>[0-9][0-9]?)
        -(?P<day>[0-9][0-9]?)
        (?:(?:[Tt]|[ \t]+)
        (?P<hour>[0-9][0-9]?)
        :(?P<minute>[0-9][0-9])
        :(?P<second>[0-9][0-9])
        (?:\.(?P<fraction>[0-9]*))?
        (?:[ \t]*(?P<tz>Z|(?P<tz_sign>[-+])(?P<tz_hour>[0-9][0-9]?)
        (?::(?P<tz_minute>[0-9][0-9]))?))?)?$""",
    re.VERBOSE,
)


def _to_int(text: str):
    if _INT_DEC.match(text):
        return int(text.replace("_", ""), 10)
    if _INT_HEX.match(text):
        return int(text.replace("_", ""), 16)
    if _INT_OCT_12.match(text):
        return int(text.replace("_", ""), 8)
    if _INT_OCT.match(text):
        return int(text.replace("_", ""), 8)
    if _INT_BIN.match(text):
        return int(text.replace("_", ""), 2)
    if _INT_SEXAGESIMAL.match(text):
        sign = -1 if text[0] == "-" else 1
        value = 0
        for part in text.lstrip("+-").split(":"):
            value = value * 60 + int(part.replace("_", ""))
        return sign * value
    return None


def _to_float(text: str):
    """PyYAML's construct_yaml_float, faithfully: the resolver regex
    gates every shape — text that merely contains ':' (':a',
    'http://x') is a String and must never reach the sexagesimal
    math (issue #52: float('a') ValueError out of safe_dump)."""
    t = text.replace("_", "").lower()
    sign = -1 if t[0] == "-" else 1
    if t[0] in "+-":
        t = t[1:]
    if t == ".inf":
        return sign * float("inf")
    if t == ".nan":
        return float("nan")
    if _FLOAT.match(text):
        if ":" in t:
            # reversed digits, base 1, *= 60 — the fraction part rides
            # its segment as a float
            value = 0.0
            base = 1.0
            for part in reversed(t.split(":")):
                value += float(part) * base
                base *= 60
            return sign * value
        return sign * float(t)
    return None


def _to_timestamp(text: str):
    # cheap reject first: the regex ran on every implicit-plain scalar
    # and its cost dominated string-heavy loads — a timestamp is 8..40
    # chars and always contains '-' (date) or ':' (time)
    if not (8 <= len(text) <= 40) or not ("-" in text or ":" in text):
        return None
    m = _TIMESTAMP.match(text)
    if m is None:
        return None
    g = m.groupdict()
    year, month, day = int(g["year"]), int(g["month"]), int(g["day"])
    if not g["hour"]:
        return _dt.date(year, month, day)
    fraction = g["fraction"] or ""
    micro = int(fraction[:6].ljust(6, "0")) if fraction else 0
    tzinfo = None
    if g["tz_sign"]:
        delta = _dt.timedelta(hours=int(g["tz_hour"]),
                              minutes=int(g["tz_minute"] or 0))
        if g["tz_sign"] == "-":
            delta = -delta
        tzinfo = _dt.timezone(delta)
    elif g["tz"] == "Z":
        tzinfo = _dt.timezone.utc
    return _dt.datetime(year, month, day, int(g["hour"]), int(g["minute"]),
                        int(g["second"]), micro, tzinfo=tzinfo)


def _value(value: bytes, tag_id: int, flags: int, line: int = 0, column: int = 0):
    """A scalar's Python value: byte-level fast paths for the shapes
    that dominate real documents (int()/float() accept bytes), the
    full PyYAML-conversion layer for everything else.

    A resolver INT/FLOAT/BOOL verdict the conversion layer cannot
    build is an explicitly-tagged scalar the constructor rejects
    (``!!int xyz`` — implicit plain text never arrives mis-shaped,
    the resolver tagged it). PyYAML's SafeLoader lets the raw
    int()/dict-lookup error escape there; this binding raises
    ConstructorError (catchable as yaml.YAMLError) in both walks."""
    if tag_id == F.TAG_STR:
        text = value.decode("utf-8")
        if flags & F.EF_IMPLICIT:
            # the C resolver tags only FULL timestamps (Psych's
            # grammar); PyYAML also accepts date-only forms — a
            # plain scalar shaped like a date becomes one here. The
            # dumper quotes strings that would re-shape.
            ts = _to_timestamp(text)
            if ts is not None:
                return ts
            big = _maybe_bigint(text)
            if big is not None:
                return big
        return text
    if tag_id == F.TAG_INT:
        # digits-only (with optional sign, no leading zero — PyYAML
        # reads those as octal) is the overwhelming shape
        body = value[1:] if value[:1] in (b"-", b"+") else value
        if body.isdigit() and (body[:1] != b"0" or len(body) == 1):
            return int(value)
        text = value.decode("utf-8")
        v = _to_int(text)
        if v is None:
            raise F.ConstructorError(
                "could not construct an int from %r" % text, line, column)
        return v
    if tag_id == F.TAG_BINARY:
        # PyYAML's constructor: !!binary -> base64-decoded bytes (the
        # lenient decode tolerates folded-block whitespace)
        import base64

        return base64.b64decode(value)
    if tag_id == F.TAG_NULL:
        return None
    if tag_id == F.TAG_FLOAT:
        # the C tag follows the 1.1 grammar; PyYAML additionally
        # requires the dot — with a dot and no sexagesimal ':' the
        # C float() is exact
        if b":" not in value and b"." in value:
            try:
                return float(value)
            except ValueError:
                pass
        text = value.decode("utf-8")
        v = _to_float(text)
        if v is None:
            raise F.ConstructorError(
                "could not construct a float from %r" % text, line, column)
        return v
    text = value.decode("utf-8")
    if tag_id == F.TAG_BOOL:
        # Psych resolves single-char y/n as bool; PyYAML does not —
        # this binding follows PyYAML (the override yeptris-ruby
        # documents for Psych parity)
        if len(text) == 1:
            return text
        lowered = text.lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
        raise F.ConstructorError(
            "could not construct a bool from %r" % text, line, column)
    if tag_id == F.TAG_TIMESTAMP:
        v = _to_timestamp(text)
        return text if v is None else v
    return text


def _kind_name(value) -> str:
    """PyYAML's node.id vocabulary for constructor error messages."""
    if isinstance(value, dict):
        return "mapping"
    if isinstance(value, list):
        return "sequence"
    return "scalar"


def _merge(target, source, line: int = 0, column: int = 0, keys_only: bool = False) -> None:
    """'<<' merge: existing keys win; sequences merge in order. The
    merge value MUST be a mapping or a sequence of mappings (PyYAML's
    flatten_mapping) — anything else raises ConstructorError with
    PyYAML's exact problem string. The walks used to disagree here
    (the columns walk dropped a scalar merge value silently, the
    record walk kept it as a literal '<<' key); both now reject.

    keys_only: the target is a !!set — PyYAML's flatten_mapping runs
    for set mappings too, contributing the merge source's KEYS (the
    values are constructed and discarded by its set.update(mapping))."""
    if isinstance(source, dict):
        if keys_only:
            target.update(source)
            return
        for k, v in source.items():
            target.setdefault(k, v)
    elif isinstance(source, list):
        for item in source:
            if not isinstance(item, dict):
                raise F.ConstructorError(
                    "expected a mapping for merging, but found %s"
                    % _kind_name(item), line, column)
            if keys_only:
                target.update(item)
                continue
            for k, v in item.items():
                target.setdefault(k, v)
    else:
        raise F.ConstructorError(
            "expected a mapping or list of mappings for merging, but "
            "found %s" % _kind_name(source), line, column)


# The collection tags the SafeLoader registers constructors for
# (yaml/constructor.py): !!set builds a Python set of the mapping's
# keys, !!omap/!!pairs build a list of pairs. The engine resolves the
# shorthand to the full URI, so the comparisons are exact-bytes.
_SET_TAG = b"tag:yaml.org,2002:set"
_OMAP_TAG = b"tag:yaml.org,2002:omap"
_PAIRS_TAG = b"tag:yaml.org,2002:pairs"


def _coll_mode(tag: bytes):
    """A collection's explicit tag -> the constructor shape: 'set',
    'omap' (pairs list), or None for the plain default (and for every
    unregistered tag, which constructs as the plain shape — the
    carried unhandled-tag gap)."""
    if tag == _SET_TAG:
        return "set"
    if tag == _OMAP_TAG or tag == _PAIRS_TAG:
        return "omap"
    return None


# YeptrisValueKind (values.h)
# PyYAML's plain-decimal integer shape (resolver.py), beyond-int64
_PY_INT_SHAPE = re.compile(r"[-+]?[1-9][0-9_]*")


def _maybe_bigint(text: str):
    """Beyond int64 the C resolver leaves the scalar a string; PyYAML
    materializes arbitrary-precision ints — rebuild under PyYAML's
    decimal shape (sign, no leading zero, '_' separators; leading
    zeros are octal to PyYAML and never arrive here as overflow)."""
    if len(text) > 18 and _PY_INT_SHAPE.fullmatch(text):
        return int(text.replace("_", ""), 10)
    return None

_V_DOC, _V_NULL, _V_BOOL, _V_INT, _V_FLOAT = 0, 1, 2, 3, 4
_V_STR, _V_TS, _V_SEQ, _V_MAP, _V_CLOSE, _V_ALIAS, _V_ANCHOR = 5, 6, 7, 8, 9, 10, 11


def _cvalue(kind, tag, text: bytes, b: int, pay: int):
    """A columnar scalar's Python value — the same conversion layer
    _value applies, entered with the C-pre-converted payload where
    the fast paths allow it."""
    if kind == _V_STR:
        if tag != F.TAG_STR:
            # An explicitly tagged scalar: ONE constructor per tag for
            # both walks. The engine leaves kind STR whenever the tag's
            # own conversion did not run — a !!binary (decoded here), a
            # beyond-int64 !!int, or a mis-shaped !!int/!!float the
            # constructor must reject. _value IS the record walk's
            # layer, so the two cannot drift (#237: this arm used to
            # answer the raw text, silently, where that walk raised).
            return _value(text, tag, F.EF_IMPLICIT if b == 1 else 0)
        s = text.decode("utf-8")
        if b == 1:  # implicit-plain: PyYAML's date-only timestamps
            ts = _to_timestamp(s)
            if ts is not None:
                return ts
            big = _maybe_bigint(s)
            if big is not None:
                return big
        return s
    if kind == _V_INT:
        body = text[1:] if text[:1] in (b"-", b"+") else text
        if body.isdigit() and (body[:1] != b"0" or len(body) == 1):
            return pay  # the C conversion already ran
        s = text.decode("utf-8")
        v = _to_int(s)
        if v is None:
            # the columnar drain carries no marks — the message is
            # unmarked, like every columns-walk error
            raise F.ConstructorError("could not construct an int from %r" % s)
        return v
    if kind == _V_NULL:
        return None
    if kind == _V_FLOAT:
        if b":" not in text and b"." in text:
            return struct.unpack("<d", struct.pack("<q", pay))[0]
        s = text.decode("utf-8")
        v = _to_float(s)
        if v is None:
            raise F.ConstructorError("could not construct a float from %r" % s)
        return v
    s = text.decode("utf-8")
    if kind == _V_BOOL:
        if len(s) == 1:
            return s
        lowered = s.lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
        # bools[i] is the BOOL PAYLOAD here, not the implicit flag —
        # the word sets are the lockstep verdict with the record walk
        raise F.ConstructorError("could not construct a bool from %r" % s)
    if kind == _V_TS:
        v = _to_timestamp(s)
        return s if v is None else v
    return s


def load_all_columns(yaml, schema: int = F.SCHEMA_11_COMPAT):
    """Every document, via the columnar value stream (libyeptris >
    0.1.1; feature-detected). The walk is load_all's lockstep twin —
    same placement semantics, fields from tight columns."""
    kinds, tags, is_keys, bools, offs, lens, pays, arena, close = F.drain_columns(
        _as_bytes(yaml), schema)
    try:
        docs: list = []
        stack: list = []
        pending_key: list = [_NO_KEY]
        pending_tag: list = [None]
        anchors: dict = {}
        merge_targets: dict = {}
        pending_anchor = None
        # per open container: 'set' (a !!set — keys only), 'omap' (a
        # !!omap/!!pairs — the pairs list), 'omap_member' (the
        # single-pair mapping PyYAML requires per omap entry), None for
        # the plain shapes
        modes: list = [None]

        def _place(v, tag):
            if stack:
                parent = stack[-1]
                pt = type(parent)
                if pt is list:
                    if modes[-1] == "omap":
                        # a member placed directly (a scalar, or an
                        # alias to one): PyYAML's construct_yaml_omap
                        # requires a mapping per entry. An aliased
                        # single-pair mapping contributes its pair.
                        if type(v) is dict:
                            if len(v) != 1:
                                raise F.ConstructorError(
                                    "while constructing an ordered map: "
                                    "expected a single mapping item, but "
                                    "found %d items" % len(v))
                            parent.append(next(iter(v.items())))
                        else:
                            raise F.ConstructorError(
                                "while constructing an ordered map: "
                                "expected a mapping of length 1, but "
                                "found %s" % _kind_name(v))
                    else:
                        parent.append(v)
                elif pt is set:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = tag
                    else:
                        pending_key[-1] = _NO_KEY
                        # PyYAML's construct_yaml_set builds the full
                        # mapping then updates the set with its KEYS —
                        # the values are constructed and discarded
                        if key == "<<" and pending_tag[-1] == TAG_MERGE:
                            if type(v) in (dict, list) and not v:
                                merge_targets[id(v)] = parent
                            else:
                                _merge(parent, v, keys_only=True)
                        else:
                            try:
                                parent.add(key)
                            except TypeError:
                                raise F.ConstructorError(
                                    "while constructing a set: found "
                                    "unhashable key %r" % (key,)) from None
                else:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = tag
                    else:
                        pending_key[-1] = _NO_KEY
                        if key == "<<" and pending_tag[-1] == TAG_MERGE:
                            if type(v) in (dict, list) and not v:
                                merge_targets[id(v)] = parent
                            else:
                                _merge(parent, v)
                        else:
                            parent[key] = v
            else:
                docs[-1] = v

        # An all-ASCII arena decodes ONCE: byte offsets are str indices
        # there, so a scalar is one str slice instead of a bytes slice
        # plus a decode.
        sarena = arena.decode("utf-8") if arena.isascii() else None
        to_timestamp, maybe_bigint, cvalue = _to_timestamp, _maybe_bigint, _cvalue
        TAG_MERGE, TAG_STR = F.TAG_MERGE, F.TAG_STR
        n = len(kinds)
        i = 0
        while i < n:
            kind = kinds[i]
            if (kind == _V_STR and is_keys[i] and i + 1 < n
                    and not is_keys[i + 1] and pending_anchor is None
                    and stack and type(stack[-1]) is dict
                    and _V_DOC < (k1 := kinds[i + 1]) < _V_SEQ):
                # the dominant shape: a str key and a SCALAR value in a
                # map — both placed directly, the same conversions as
                # _cvalue's arms. The cheap reject gates of the date and
                # big-int reshapes are inlined too: two calls per
                # implicit-plain scalar were a measurable share of the
                # walk. The omap member count rides the close
                # (len(members)), so this path stays byte-identical to
                # pristine. An UNTAGGED (or !!str) key keeps that inline
                # route; a tagged key or value drops to the conversion
                # layer instead of its raw text (#237).
                o, l = offs[i], lens[i]
                o2, l2 = offs[i + 1], lens[i + 1]
                tag0 = tags[i]
                if tag0 == TAG_STR:
                    key = sarena[o:o + l] if sarena is not None else arena[o:o + l].decode("utf-8")
                    if bools[i] == 1:  # implicit-plain: date reshape, symbol scan
                        # the byte window is a superset of _to_timestamp's own
                        # (8..40 characters): only non-ASCII digits tell the
                        # two apart, and those re-check their length inside
                        if 8 <= l <= 64 and ("-" in key or ":" in key):
                            ts = to_timestamp(key)
                            if ts is not None:
                                key = ts
                            elif l > 18:
                                big = maybe_bigint(key)
                                if big is not None:
                                    key = big
                        elif l > 18:
                            big = maybe_bigint(key)
                            if big is not None:
                                key = big
                else:
                    # A TAGGED key takes the conversion layer, never the
                    # raw slice. This step used to read the key's tag only
                    # when the value was NOT a str, so `!!binary a2V5: v`
                    # kept its base64 text (the record walk decodes) and a
                    # mis-shaped `!!int xyz` answered a plain key (that walk
                    # raises ConstructorError) — one input, two trees (#237).
                    key = cvalue(_V_STR, tag0, arena[o:o + l], bools[i], pays[i])
                if key != "<<":
                    if k1 == _V_STR:
                        if tags[i + 1] == TAG_STR:
                            val = (sarena[o2:o2 + l2] if sarena is not None
                                   else arena[o2:o2 + l2].decode("utf-8"))
                            if bools[i + 1] == 1:
                                if 8 <= l2 <= 64 and ("-" in val or ":" in val):
                                    ts = to_timestamp(val)
                                    if ts is not None:
                                        val = ts
                                    elif l2 > 18:
                                        big = maybe_bigint(val)
                                        if big is not None:
                                            val = big
                                elif l2 > 18:
                                    big = maybe_bigint(val)
                                    if big is not None:
                                        val = big
                        else:
                            # the VALUE's tag rides the same layer: a tagged
                            # value used to reach this step as its raw text
                            # (#237 — and this is also what keeps a
                            # !!binary merge value on the merge gate below,
                            # which the old binary shortcut used to bypass)
                            val = cvalue(_V_STR, tags[i + 1],
                                         arena[o2:o2 + l2] if l2 else b"",
                                         bools[i + 1], pays[i + 1])
                    elif k1 == _V_NULL:
                        val = None
                    elif k1 == _V_INT:
                        text = arena[o2:o2 + l2] if l2 else b""
                        body = text[1:] if text[:1] in (b"-", b"+") else text
                        if body.isdigit() and (body[:1] != b"0" or len(body) == 1):
                            val = pays[i + 1]  # the C conversion already ran
                        else:
                            val = cvalue(k1, tags[i + 1], text, bools[i + 1],
                                         pays[i + 1])
                    elif k1 == _V_BOOL:
                        s = (sarena[o2:o2 + l2] if sarena is not None
                             else arena[o2:o2 + l2].decode("utf-8"))
                        if len(s) == 1:
                            # single-char y/n resolve bool to the engine,
                            # but are strings to PyYAML
                            val = s
                        else:
                            lowered = s.lower()
                            if lowered in _BOOL_TRUE:
                                val = True
                            elif lowered in _BOOL_FALSE:
                                val = False
                            else:
                                raise F.ConstructorError(
                                    "could not construct a bool from %r" % s)
                    else:  # _V_FLOAT, _V_TS: the conversion layer
                        val = cvalue(k1, tags[i + 1], arena[o2:o2 + l2] if l2 else b"",
                                     bools[i + 1], pays[i + 1])
                    stack[-1][key] = val
                    i += 2
                    continue
            if kind == _V_STR:
                o, l = offs[i], lens[i]
                tag0 = tags[i]
                if tag0 == TAG_STR:
                    v = sarena[o:o + l] if sarena is not None else arena[o:o + l].decode("utf-8")
                    if bools[i] == 1:
                        if 8 <= l <= 64 and ("-" in v or ":" in v):
                            ts = to_timestamp(v)
                            if ts is not None:
                                v = ts
                            elif l > 18:
                                big = maybe_bigint(v)
                                if big is not None:
                                    v = big
                        elif l > 18:
                            big = maybe_bigint(v)
                            if big is not None:
                                v = big
                else:
                    # a tagged scalar (key OR value): the conversion layer
                    # decides — the same one the pair step above rides, so
                    # the walk cannot disagree with itself (#237)
                    v = cvalue(_V_STR, tag0, arena[o:o + l], bools[i], pays[i])
                if pending_anchor is not None:
                    anchors[pending_anchor] = v
                    pending_anchor = None
                _place(v, tag0)
            elif kind == _V_MAP or kind == _V_SEQ:
                # the engine surfaces the collection's explicit tag on
                # the open's span (off/len; 0/0 when untagged — old
                # libraries included, so this degrades to the plain
                # shapes there). The common untagged case pays no
                # slice and no call.
                tl = lens[i]
                mode = _coll_mode(arena[offs[i]:offs[i] + tl]) if tl else None
                parent_is_omap = bool(stack) and modes[-1] == "omap"
                if parent_is_omap:
                    # every omap member is a mapping of length 1; its
                    # own tag is ignored — PyYAML iterates the member's
                    # composed pairs (a !!set-tagged member contributes
                    # the pairs, not a set). The pairs tuple lands at
                    # close.
                    if kind != _V_MAP:
                        raise F.ConstructorError(
                            "while constructing an ordered map: expected a "
                            "mapping of length 1, but found sequence")
                    mode = None
                if mode == "set":
                    if kind != _V_MAP:
                        # construct_yaml_set routes through
                        # construct_mapping: a sequence node is the
                        # constructor error
                        raise F.ConstructorError(
                            "while constructing a set: expected a mapping "
                            "node, but found sequence")
                    fresh = set()
                elif mode == "omap":
                    if kind != _V_SEQ:
                        raise F.ConstructorError(
                            "while constructing an ordered map: expected a "
                            "sequence, but found mapping")
                    fresh = []
                else:
                    fresh = {} if kind == _V_MAP else []
                if pending_anchor is not None:
                    anchors[pending_anchor] = fresh
                    pending_anchor = None
                if not parent_is_omap:
                    _place(fresh, TAG_STR)
                stack.append(fresh)
                modes.append("omap_member" if parent_is_omap else mode)
                pending_key.append(_NO_KEY)
                pending_tag.append(None)
            elif kind == _V_CLOSE:
                key_tag = pending_tag[-1]  # the last key this frame placed
                closed = stack.pop()
                pending_key.pop()
                pending_tag.pop()
                mode = modes.pop()
                if mode == "omap_member":
                    # PyYAML checks len(subnode.value) == 1 on the
                    # composed member (so the count dominates), then
                    # constructs the pair's KEY — a sole PLAIN '<<'
                    # pair (literal, or left empty by a deferred empty
                    # merge value) has no constructor there: the omap
                    # path never flattens merges
                    if len(closed) > 1:
                        raise F.ConstructorError(
                            "while constructing an ordered map: expected a "
                            "single mapping item, but found %d items"
                            % len(closed))
                    if key_tag == TAG_MERGE:
                        raise F.ConstructorError(
                            "could not determine a constructor for the tag "
                            "'tag:yaml.org,2002:merge'")
                    if len(closed) != 1:
                        raise F.ConstructorError(
                            "while constructing an ordered map: expected a "
                            "single mapping item, but found 0 items")
                    stack[-1].append(next(iter(closed.items())))
                target = merge_targets.pop(id(closed), None)
                if target is not None:
                    if type(target) is set:
                        _merge(target, closed, keys_only=True)
                    else:
                        _merge(target, closed)
            elif kind == _V_DOC:
                # anchors are per-document (PyYAML's composer resets
                # per document): a later document's alias must not
                # resolve into an earlier one's name
                anchors.clear()
                docs.append(None)
            elif kind == _V_ALIAS:
                l = lens[i]
                name = arena[offs[i]:offs[i] + l] if l else b""
                if name not in anchors:
                    # PyYAML's composer: the scanner carries any name,
                    # an unresolvable one is the load's error
                    # (ComposerError, catchable as the legacy
                    # ParseError; the columnar drain carries no marks)
                    raise F.ComposerError(
                        "found undefined alias '%s'"
                        % name.decode("utf-8", "replace"))
                _place(anchors[name], TAG_STR)
            elif kind == _V_ANCHOR:
                pending_anchor = arena[offs[i]:offs[i] + lens[i]]
            else:
                o, l = offs[i], lens[i]
                text = arena[o:o + l] if l else b""
                v = _cvalue(kind, tags[i], text, bools[i], pays[i])
                if pending_anchor is not None:
                    anchors[pending_anchor] = v
                    pending_anchor = None
                _place(v, tags[i])
            i += 1
        return docs
    finally:
        close()


def load_all(yaml, schema: int = F.SCHEMA_11_COMPAT):
    """Every document in the stream, in order."""
    records, arena = F.drain(_as_bytes(yaml), schema)
    return _walk_records(records, arena)


def _walk_records(records: bytes, arena: bytes) -> list:
    """The record-walk constructor — the typing SSOT shared by
    ``load_all`` and the chunk feeds (``events.Feed`` /
    ``load_all_async``). One document stream's records + arena in,
    the document list out: the two bulk buffers are plain bytes (a
    drain copy, or one feed chunk's drained copy), so the walk holds
    no engine handle and survives the recorder's free."""
    docs: list = []
    stack: list = []
    pending_key: list = [_NO_KEY]  # key awaiting its value, per open map
    pending_tag: list = [None]   # the key's tag_id (merge is tag-driven)
    anchors: dict = {}
    merge_targets: dict = {}     # id(fresh container) -> dict to merge into
    # the !!set/!!omap constructor shapes, per open container (the
    # columns walk is the lockstep twin); mmarks keeps each omap
    # member's start mark for the shape errors
    modes: list = [None]
    mmarks: list = [(0, 0)]

    # hot loop: C-level record iteration with the placement logic
    # inlined (this walk is the bulk of load time; a function call
    # per event is measurable in CPython)
    # An all-ASCII arena decodes ONCE (byte offsets are str indices
    # there), and the dominant scalar arms take their conversions
    # inline -- _value stays the conversion layer for everything else.
    sarena = arena.decode("utf-8") if arena.isascii() else None
    EF_IMPLICIT, TAG_STR, TAG_INT, TAG_NULL = (F.EF_IMPLICIT, F.TAG_STR,
                                               F.TAG_INT, F.TAG_NULL)
    to_timestamp, maybe_bigint = _to_timestamp, _maybe_bigint
    for rec in _RECORD.iter_unpack(records):
        etype = rec[0]
        tag_id = rec[3]
        if etype == F.SCALAR:
            v_off, v_len = rec[8], rec[9]
            flags = rec[2]
            if tag_id == TAG_STR:
                if sarena is not None:
                    v = sarena[v_off:v_off + v_len]
                else:
                    v = arena[v_off:v_off + v_len].decode("utf-8")
                if flags & EF_IMPLICIT:
                    # the cheap reject gates of the date / big-int
                    # reshapes, inlined. The byte window is a superset of
                    # _to_timestamp's own (8..40 characters): only
                    # non-ASCII digits tell the two apart, and those
                    # re-check their length inside.
                    if 8 <= v_len <= 64 and ("-" in v or ":" in v):
                        ts = to_timestamp(v)
                        if ts is not None:
                            v = ts
                        elif v_len > 18:
                            big = maybe_bigint(v)
                            if big is not None:
                                v = big
                    elif v_len > 18:
                        big = maybe_bigint(v)
                        if big is not None:
                            v = big
            elif tag_id == TAG_NULL:
                v = None
            else:
                value = arena[v_off:v_off + v_len] if v_len else b""
                if tag_id == TAG_INT:
                    # digits-only (with optional sign, no leading zero --
                    # PyYAML reads those as octal) is the overwhelming shape
                    body = value[1:] if value[:1] in (b"-", b"+") else value
                    if body.isdigit() and (body[:1] != b"0" or len(body) == 1):
                        v = int(value)
                    else:
                        v = _value(value, tag_id, flags, rec[4], rec[5])
                else:
                    v = _value(value, tag_id, flags, rec[4], rec[5])
            a_len = rec[11]
            if a_len:
                anchors[arena[rec[10]:rec[10] + a_len]] = v
            if stack:
                parent = stack[-1]
                ptype = type(parent)
                if ptype is list:
                    if modes[-1] == "omap":
                        # a scalar member placed directly in an omap:
                        # PyYAML requires a mapping of length 1 per entry
                        raise F.ConstructorError(
                            "while constructing an ordered map: expected "
                            "a mapping of length 1, but found scalar",
                            rec[4], rec[5])
                    parent.append(v)
                elif ptype is set:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = tag_id
                    else:
                        pending_key[-1] = _NO_KEY
                        # the set gets the KEYS (construct_yaml_set's
                        # data.update(mapping) discards the values)
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE:
                            if type(v) in (dict, list) and not v:
                                merge_targets[id(v)] = parent
                            else:
                                _merge(parent, v, rec[4], rec[5], keys_only=True)
                        else:
                            try:
                                parent.add(key)
                            except TypeError:
                                raise F.ConstructorError(
                                    "while constructing a set: found "
                                    "unhashable key %r" % (key,),
                                    rec[4], rec[5]) from None
                else:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = tag_id
                    else:
                        pending_key[-1] = _NO_KEY
                        # the merge decision is the KEY's resolver tag
                        # (a quoted '<<' is a literal key) — the value's
                        # tag_id said nothing about merging, which is
                        # what let `<<: 5` slip through as a literal
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE:
                            if type(v) in (dict, list) and not v:
                                merge_targets[id(v)] = parent
                            else:
                                _merge(parent, v, rec[4], rec[5])
                        else:
                            parent[key] = v
            else:
                docs[-1] = v
        elif etype == F.MAPPING_START or etype == F.SEQUENCE_START:
            # the collection's explicit tag text rides the record's
            # tag_off/tag_len (arena slice; 0/0 when untagged). The
            # common untagged case pays no slice.
            t_len = rec[13]
            mode = _coll_mode(arena[rec[12]:rec[12] + t_len]) if t_len else None
            parent_is_omap = bool(stack) and modes[-1] == "omap"
            if parent_is_omap:
                # every omap member is a mapping of length 1 (PyYAML
                # checks the node kind; the member's own tag is
                # ignored — its composed pairs are what constructs, so
                # a !!set-tagged member contributes the pairs, not a
                # set)
                if etype != F.MAPPING_START:
                    raise F.ConstructorError(
                        "while constructing an ordered map: expected a "
                        "mapping of length 1, but found sequence",
                        rec[4], rec[5])
                mode = None
            if mode == "set":
                if etype != F.MAPPING_START:
                    # construct_yaml_set routes through construct_mapping
                    raise F.ConstructorError(
                        "while constructing a set: expected a mapping node, "
                        "but found sequence", rec[4], rec[5])
                fresh = set()
            elif mode == "omap":
                if etype != F.SEQUENCE_START:
                    raise F.ConstructorError(
                        "while constructing an ordered map: expected a "
                        "sequence, but found mapping", rec[4], rec[5])
                fresh = []
            else:
                fresh = {} if etype == F.MAPPING_START else []
            a_len = rec[11]
            if a_len:
                anchors[arena[rec[10]:rec[10] + a_len]] = fresh
            if parent_is_omap:
                pass  # the member's pair tuple lands in the parent at close
            elif stack:
                parent = stack[-1]
                ptype = type(parent)
                if ptype is list:
                    parent.append(fresh)
                elif ptype is set:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = fresh
                        pending_tag[-1] = F.TAG_STR
                    else:
                        pending_key[-1] = _NO_KEY
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE and not fresh:
                            merge_targets[id(fresh)] = parent
                        else:
                            try:
                                parent.add(key)
                            except TypeError:
                                raise F.ConstructorError(
                                    "while constructing a set: found "
                                    "unhashable key %r" % (key,),
                                    rec[4], rec[5]) from None
                else:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = fresh
                        pending_tag[-1] = F.TAG_STR
                    else:
                        pending_key[-1] = _NO_KEY
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE and not fresh:
                            merge_targets[id(fresh)] = parent
                        else:
                            parent[key] = fresh
            else:
                docs[-1] = fresh
            stack.append(fresh)
            modes.append("omap_member" if parent_is_omap else mode)
            mmarks.append((rec[4], rec[5]))
            pending_key.append(_NO_KEY)
            pending_tag.append(None)
        elif etype == F.MAPPING_END or etype == F.SEQUENCE_END:
            key_tag = pending_tag[-1]  # the last key this frame placed
            closed = stack.pop()
            pending_key.pop()
            pending_tag.pop()
            mode = modes.pop()
            mark = mmarks.pop()
            if mode == "omap_member":
                # PyYAML checks len(subnode.value) == 1 on the composed
                # member (so the count dominates), then constructs the
                # pair's KEY — a sole PLAIN '<<' pair (literal, or left
                # empty by a deferred empty merge value) has no
                # constructor there: the omap path never flattens merges
                if len(closed) > 1:
                    raise F.ConstructorError(
                        "while constructing an ordered map: expected a "
                        "single mapping item, but found %d items"
                        % len(closed), *mark)
                if key_tag == F.TAG_MERGE:
                    raise F.ConstructorError(
                        "could not determine a constructor for the tag "
                        "'tag:yaml.org,2002:merge'", *mark)
                if len(closed) != 1:
                    raise F.ConstructorError(
                        "while constructing an ordered map: expected a "
                        "single mapping item, but found 0 items", *mark)
                stack[-1].append(next(iter(closed.items())))
            target = merge_targets.pop(id(closed), None)
            if target is not None:
                if type(target) is set:
                    _merge(target, closed, keys_only=True)
                else:
                    _merge(target, closed)
        elif etype == F.DOCUMENT_START:
            # anchors are per-document (PyYAML's composer resets per
            # document): a later document's alias must not resolve
            # into an earlier one's name
            anchors.clear()
            docs.append(None)
        elif etype == F.ALIAS:
            # the alias NAME lives in the value field (events.h)
            rec_v_len = rec[9]
            name = arena[rec[8]:rec[8] + rec_v_len] if rec_v_len else b""
            if name not in anchors:
                # PyYAML's composer: the scanner carries any name, an
                # unresolvable one is the load's error (ComposerError,
                # catchable as the legacy ParseError)
                raise F.ComposerError(
                    "found undefined alias '%s'" % name.decode("utf-8", "replace"),
                    rec[4], rec[5])
            v = anchors[name]
            if stack:
                parent = stack[-1]
                ptype = type(parent)
                if ptype is list:
                    if modes[-1] == "omap":
                        # an aliased member: the anchored value must be
                        # a single-pair mapping whose pair becomes the
                        # entry (PyYAML resolves the alias node first)
                        if type(v) is dict:
                            if len(v) != 1:
                                raise F.ConstructorError(
                                    "while constructing an ordered map: "
                                    "expected a single mapping item, but "
                                    "found %d items" % len(v), rec[4], rec[5])
                            parent.append(next(iter(v.items())))
                        else:
                            raise F.ConstructorError(
                                "while constructing an ordered map: "
                                "expected a mapping of length 1, but "
                                "found %s" % _kind_name(v), rec[4], rec[5])
                    else:
                        parent.append(v)
                elif ptype is set:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = F.TAG_STR
                    else:
                        pending_key[-1] = _NO_KEY
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE:
                            _merge(parent, v, rec[4], rec[5], keys_only=True)
                        else:
                            try:
                                parent.add(key)
                            except TypeError:
                                raise F.ConstructorError(
                                    "while constructing a set: found "
                                    "unhashable key %r" % (key,),
                                    rec[4], rec[5]) from None
                else:
                    key = pending_key[-1]
                    if key is _NO_KEY:
                        pending_key[-1] = v
                        pending_tag[-1] = F.TAG_STR
                    else:
                        pending_key[-1] = _NO_KEY
                        if key == "<<" and pending_tag[-1] == F.TAG_MERGE:
                            _merge(parent, v, rec[4], rec[5])
                        else:
                            parent[key] = v
            else:
                docs[-1] = v
    return docs


def _as_bytes(yaml) -> bytes:
    if isinstance(yaml, (bytes, bytearray)):
        return bytes(yaml)
    if isinstance(yaml, str):
        return yaml.encode("utf-8")
    # typed, never attribute-probed: every file-like is an io.IOBase
    # (file, BytesIO, StringIO's wrapper)
    if not isinstance(yaml, io.IOBase):
        raise TypeError("expected str, bytes, or a file-like object")
    data = yaml.read()
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data)


def _load_all_fast(yaml, schema: int = F.SCHEMA_11_COMPAT):
    if F.COLUMNS:
        return load_all_columns(yaml, schema)
    return load_all(yaml, schema)


def load(yaml, schema: int = F.SCHEMA_11_COMPAT):
    """The first document of the stream, or None when empty."""
    docs = _load_all_fast(yaml, schema)
    return docs[0] if docs else None


async def load_all_async(stream: StreamLike, *,
                         schema: int = F.SCHEMA_11_COMPAT,
                         chunk_size: int = _DEFAULT_CHUNK) -> AsyncIterator[Any]:
    """Async twin of :func:`load_all` (issue #253): read ``stream`` in
    chunks and yield every document as the chunk that closes it
    arrives — memory bounded by the largest document, never the
    stream.

    ``stream`` may be an async file object (``await stream.read(n)``),
    any async iterable of byte chunks, a sync file-like, or an
    in-memory buffer (``yeptris._stream`` has the full table); pure
    asyncio, no threads. ``chunk_size`` bounds one read.

    Document identity: every document is the value ``load_all`` /
    ``yaml.safe_load_all`` answer over the whole stream — the SAME
    record walk materializes both (``_walk_records``, one typing SSOT)
    — for EVERY chunk split point: the recorder's records are
    document-aligned (a document parses once its closing marker or the
    final flush arrives), so anchors, merge keys and typing never see
    a chunk boundary.

    Error law: a rejected stream raises the same stage error ``load_all``
    does, at the same engine line:col (both ride the recorder). The
    documents EARLIER chunks already closed have been yielded by then —
    the one streaming divergence from the bulk drain, which raises
    before its first document. UTF-16/32 input raises ReaderError
    exactly as ``load_all`` does (the engine's chunked-route encoding
    gate; ``yeptris.events.aiterparse`` carries the incremental
    transcode for the event stream).

    The recorder is freed on EVERY exit path — generator close and
    ``CancelledError`` included: the cleanup is synchronous inside a
    ``finally``."""
    feed = Feed(schema)
    try:
        async for chunk in achunks(stream, chunk_size):
            records, arena = feed._step(chunk, False)
            if feed._err is not None:
                raise feed._err
            for doc in _walk_records(records, arena):
                yield doc
        records, arena = feed._step(b"", True)
        if feed._err is not None:
            raise feed._err
        for doc in _walk_records(records, arena):
            yield doc
    finally:
        feed.close()


# the PyYAML-facing name for the same generator (yaml.safe_load_all's
# async twin; one implementation, two spellings — the yaml module's law)
safe_load_all_async = load_all_async


def each_document(yaml, schema: int = F.SCHEMA_11_COMPAT, max_depth: int = 0):
    """The tolerant per-document walk (engine #921, py#168): yields
    (document, None) for every valid document and (None, error) for
    every failed one — in stream order, LAZY (nothing parses until
    iteration starts, the load_all law). A parse-class failure yields
    its error carrying the failed document's OWN line/column and its
    stream index, and the walk CONTINUES at the next line-start marker
    — the valid documents after a bad one are kept. The stream-fatal
    classes (memory/encoding) yield their error and end the walk; an
    unrecoverable tail ends it. Each frame materializes through the
    same drain as load_all (the engine's slice accessor): one typing
    SSOT, zero divergence."""
    if not (F.STREAM_ITER_AVAILABLE and F.STREAM_FRAMES_AVAILABLE):
        raise ImportError(
            "each_document requires libyeptris with the stream "
            "iterator's slice accessor (the engine's slice release); "
            "set YEPTRIS_LIB_PATH to a newer build")
    data = _as_bytes(yaml)
    opts = F._ParseOptions(schema=schema, max_depth=max_depth)
    it = F._lib.yeptris_stream_iter_new(data, len(data), ctypes.byref(opts))
    if not it:
        raise F.ParseError("stream iterator alloc failed", 0, 0)
    doc_p = F._p()
    idx = ctypes.c_size_t(0)
    off = ctypes.c_size_t(0)
    ln = ctypes.c_size_t(0)
    line = ctypes.c_uint32(0)
    col = ctypes.c_uint32(0)
    buf_p = ctypes.pointer(ctypes.c_char(b"\0"))
    buf_len = ctypes.c_size_t(0)
    try:
        while True:
            st = F._lib.yeptris_stream_iter_next(it, ctypes.byref(doc_p),
                                                 ctypes.byref(idx))
            if st == F.OK and not doc_p.value:
                return  # the stream is over
            if st == F.OK:
                if F._lib.yeptris_stream_iter_slice(
                        it, ctypes.byref(off), ctypes.byref(ln)) != F.OK:
                    raise F.ParseError("stream iterator lost the frame", 0, 0)
                if F._lib.yeptris_stream_iter_buffer(
                        it, ctypes.byref(buf_p), ctypes.byref(buf_len)) != F.OK:
                    raise F.ParseError("stream iterator lost its buffer", 0, 0)
                addr = ctypes.addressof(buf_p.contents) + off.value
                frame = ctypes.string_at(addr, ln.value)
                # the frame is exactly one document; a bare marker
                # yields [None] — the (None, None) pair, like stdlib
                docs = _load_all_fast(frame, schema)
                yield (docs[0], None)
            else:
                F._lib.yeptris_stream_iter_status(
                    it, ctypes.byref(line), ctypes.byref(col))
                reason = ("depth limit exceeded" if st == F.ERROR_DEPTH
                          else "parse error")
                # ParserError renders "in line X, column Y" itself —
                # the message carries only the stream position
                err = F.ParserError(
                    "stream document %d: %s" % (idx.value, reason),
                    line.value, col.value)
                yield (None, err)
                if st in (F.ERROR_MEMORY, F.ERROR_ENCODING):
                    return  # stream-fatal: the iterator is done
    finally:
        F._lib.yeptris_stream_iter_free(it)
