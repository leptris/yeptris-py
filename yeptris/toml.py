"""The TOML 1.0.0 surface (toml.h, engine #1950; C 0.6.126+).

``TOML.load(source)`` — also spelled ``loads(source)``, the tomllib /
JSON habit — parses a TOML document into plain Python objects over the
engine's DOM: dict / list / str / int / float / bool (TOML has no
null). Keys are str in document order; tables, dotted-key tables and
inline tables are dicts, arrays are lists, arrays of tables are lists
of dicts.

The four TOML date/time kinds — offset date-time, local date-time,
local date, local time — are NOT coerced to datetime/date/time: they
come back as the verbatim TOML literal strings the engine stores them
as. The engine's DOM keeps the kind on the scalar's tag text
(``toml:offset-datetime``, ``toml:local-datetime``, ``toml:local-date``,
``toml:local-time``), so a caller needing the kind can read it off the
engine document; the value itself is the source text.

Failures raise :class:`TomlDecodeError` — a ``ValueError`` (tomllib's
TOMLDecodeError shape) and a ``YeptrisError`` — carrying the engine's
message (which names the 1-based line and column, e.g. "invalid
integer at line 2, column 5") plus the numeric ``.line``, ``.col`` and
``.status`` (the engine YeptrisStatus).
"""

from __future__ import annotations

import ctypes
from typing import Any

from . import _ffi as F
from ._loader import _as_bytes

__all__ = ["TOML", "TomlDecodeError", "available", "load", "loads"]


class TomlDecodeError(F.YeptrisError, ValueError):
    """Malformed TOML (or an encoding / depth failure): the engine's
    message names the 1-based line and column, and the same numbers
    ride ``.line`` / ``.col``; ``.status`` is the engine status code.
    Catchable as ``ValueError`` (tomllib's TOMLDecodeError shape) and as
    ``YeptrisError``."""

    def __init__(self, message: str = "", status: "int | None" = None,
                 line: int = 0, col: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.line = line
        self.col = col


def available() -> bool:
    """Whether the loaded libyeptris carries the TOML face (built with
    YEPTRIS_WITH_TOML, the default; absent before engine 0.6.126)."""
    return bool(F.TOML_AVAILABLE)


def load(source: Any) -> Any:
    """Parse the TOML document in ``source`` (str, bytes or a file-like
    object — the shared input coercion) into Python objects: dict /
    list / str / int / float / bool. Date/time literals stay verbatim
    strings (see the module docstring)."""
    if not F.TOML_AVAILABLE:
        raise TomlDecodeError(
            "the loaded libyeptris has no TOML support; this surface "
            "requires an engine built with YEPTRIS_WITH_TOML (0.6.126+; "
            "set YEPTRIS_LIB_PATH to a newer build)")
    raw = _as_bytes(source)
    status = ctypes.c_int(0)
    doc = F._lib.yeptris_toml_parse(raw, len(raw), 0, ctypes.byref(status))
    if not doc:
        msg, line, col = F.last_error()
        raise TomlDecodeError(msg or "invalid TOML", status=status.value,
                              line=line, col=col)
    try:
        root = F._lib.yeptris_document_root(doc, 0)
        if not root:
            return {}
        return _materialize(root)
    finally:
        F._lib.yeptris_document_free(doc)


def loads(source: Any) -> Any:
    """``load`` under the tomllib / JSON spelling: the same parser and
    the same object graph."""
    return load(source)


class TOML:
    """The TOML face as one namespace (the Ruby binding's
    ``Yeptris::TOML``): ``TOML.load(source)``, ``TOML.loads(source)``,
    ``TOML.Error``, ``TOML.available()``."""

    Error = TomlDecodeError

    @staticmethod
    def available() -> bool:
        return available()

    @staticmethod
    def load(source: Any) -> Any:
        return load(source)

    @staticmethod
    def loads(source: Any) -> Any:
        return loads(source)


def _children(node) -> list:
    """The node's children in one bulk drain: mapping KEY,VALUE pairs
    interleaved, sequence elements in order (the O(n) primitive)."""
    count = F._lib.yeptris_node_children(node, None, 0)
    if not count:
        return []
    out = (ctypes.c_void_p * count)()
    got = F._lib.yeptris_node_children(node, out, count)
    return list(out[:got])


def _text(node) -> str:
    """A scalar's (or key's) text, copied out of the document."""
    ln = F._sz(0)
    p = F._lib.yeptris_node_value(node, ctypes.byref(ln))
    if not p or ln.value == 0:
        return ""
    return ctypes.string_at(p, ln.value).decode("utf-8")


def _scalar(node) -> Any:
    """One scalar's Python value from its engine tag: INT text is
    canonical decimal, FLOAT text shortest-round-trip (with the
    Infinity/NaN words), BOOL text true/false; STR and the four
    TAG_TIMESTAMP ``toml:*`` date/time kinds answer their verbatim
    text."""
    tag = F._lib.yeptris_node_tag_id(node)
    text = _text(node)
    if tag == F.TAG_INT:
        return int(text)
    if tag == F.TAG_FLOAT:
        return float(text)
    if tag == F.TAG_BOOL:
        return text == "true"
    if tag == F.TAG_NULL:
        return None
    return text


def _materialize(root) -> Any:
    """DOM -> Python over the engine document: mapping -> dict,
    sequence -> list, scalar -> the TOML typed value. An explicit frame
    stack, no Python recursion (the document's own depth guard is the
    only limit)."""
    kind_of = F._lib.yeptris_node_kind
    # open containers: [is_map, children, count, value, next, pending_key]
    stack: list = []
    handle = root
    kind = kind_of(root)
    while True:
        if kind == F.NODE_MAPPING:
            kids = _children(handle)
            n = len(kids) // 2
            if n:
                stack.append([True, kids, n, {}, 1, _text(kids[0])])
                handle = kids[1]
                kind = kind_of(handle)
                continue
            value: Any = {}
        elif kind == F.NODE_SEQUENCE:
            kids = _children(handle)
            n = len(kids)
            if n:
                stack.append([False, kids, n, [], 1, None])
                handle = kids[0]
                kind = kind_of(handle)
                continue
            value = []
        else:  # scalar (and an alias, which TOML never produces)
            value = _scalar(handle)
        # Deliver the completed value into the open containers; when a
        # container still has children, its next child becomes the
        # handle to visit.
        while stack:
            frame = stack[-1]
            if frame[0]:
                frame[3][frame[5]] = value
            else:
                frame[3].append(value)
            nxt = frame[4]
            if nxt < frame[2]:
                frame[4] = nxt + 1
                if frame[0]:
                    frame[5] = _text(frame[1][2 * nxt])
                    handle = frame[1][2 * nxt + 1]
                else:
                    handle = frame[1][nxt]
                kind = kind_of(handle)
                break
            stack.pop()
            value = frame[3]
        else:
            return value
