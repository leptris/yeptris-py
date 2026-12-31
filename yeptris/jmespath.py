"""The JMESPath query face (jmespath.h, engine #1945; C 0.6.126+).

``JMESPath.search(expression, data)`` (also ``search(expression, data)``)
compiles the expression once and evaluates it in one C pass — over the
strict-JSON parse's lazy tape (no DOM materialization) or the parsed
DOM (the YAML leg) — returning plain Python objects (dict / list /
str / int / float / bool / None: JSON's six kinds).

``data`` is either

* a str or bytes of data TEXT: strict JSON first (the engine's
  lazy-tape route), otherwise YAML (the DOM route, YAML 1.2 core
  typing, the first document of the stream). An empty YAML stream is
  None; text neither format parses raises ``ParseError`` (when the text
  is not valid JSON it is the YAML parse's diagnostic).
* a Python object: dumped through ``yeptris.json.dumps`` (the JSON
  data model) and evaluated on the tape route; an object the dump
  refuses raises its error (``RepresenterError`` — a ``TypeError``).

Engine errors raise the matching :class:`JMESPathError` subclass:
compile-time :class:`JMESPathSyntaxError`,
:class:`JMESPathUnknownFunctionError`, :class:`JMESPathInvalidArityError`;
evaluation-time :class:`JMESPathInvalidTypeError` and
:class:`JMESPathInvalidValueError`. Every error carries ``.status`` (the
engine status code), ``.line`` and ``.col`` (1-based; compile
diagnostics point at the expression column). The ``JMESPath`` namespace
also carries the Ruby binding's short class names
(``JMESPath.SyntaxError`` and friends).
"""

from __future__ import annotations

import ctypes
import json as _stdlib_json
from typing import Any

from . import _ffi as F
from .json import dumps as _json_dumps

__all__ = [
    "JMESPath", "search", "available",
    "JMESPathError", "JMESPathSyntaxError", "JMESPathUnknownFunctionError",
    "JMESPathInvalidArityError", "JMESPathInvalidTypeError",
    "JMESPathInvalidValueError",
]


class JMESPathError(F.YeptrisError):
    """Base: every JMESPath compile or evaluation error."""

    def __init__(self, message: str = "", status: "int | None" = None,
                 line: int = 0, col: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.line = line
        self.col = col


class JMESPathSyntaxError(JMESPathError):
    """A lexical or syntax error at compile
    (YEPTRIS_ERROR_JMESPATH_SYNTAX)."""


class JMESPathUnknownFunctionError(JMESPathError):
    """A function name outside the built-in table
    (YEPTRIS_ERROR_JMESPATH_UNKNOWN_FUNCTION)."""


class JMESPathInvalidArityError(JMESPathError):
    """A wrong argument count for a built-in
    (YEPTRIS_ERROR_JMESPATH_ARITY)."""


class JMESPathInvalidTypeError(JMESPathError):
    """A function argument's type disagrees with its signature
    (YEPTRIS_ERROR_JMESPATH_TYPE)."""


class JMESPathInvalidValueError(JMESPathError):
    """A semantically invalid value — a slice step of zero
    (YEPTRIS_ERROR_JMESPATH_VALUE)."""


# error.h's status code -> the error class it raises (the five JMESPath
# classes; every other status — ARG, MEMORY, DEPTH — raises the base)
_ERROR_CLASSES = {
    F.ERROR_JMESPATH_SYNTAX: JMESPathSyntaxError,
    F.ERROR_JMESPATH_UNKNOWN_FUNCTION: JMESPathUnknownFunctionError,
    F.ERROR_JMESPATH_ARITY: JMESPathInvalidArityError,
    F.ERROR_JMESPATH_TYPE: JMESPathInvalidTypeError,
    F.ERROR_JMESPATH_VALUE: JMESPathInvalidValueError,
}


def available() -> bool:
    """Whether the loaded libyeptris carries the JMESPath face
    (engines before 0.6.126 do not)."""
    return bool(F.JMESPATH_AVAILABLE)


def search(expression: Any, data: Any) -> Any:
    """Evaluate the JMESPath ``expression`` over ``data`` and return
    the result as Python objects (see the module docstring for the two
    data routes)."""
    if not F.JMESPATH_AVAILABLE:
        raise JMESPathError(
            "the loaded libyeptris has no JMESPath support; this surface "
            "requires an engine 0.6.126+ (set YEPTRIS_LIB_PATH to a newer "
            "build)")
    if isinstance(expression, (bytes, bytearray, memoryview)):
        expr = bytes(expression)
    else:
        expr = str(expression).encode("utf-8")
    status = ctypes.c_int(0)
    compiled = F._lib.yeptris_jmespath_compile(
        expr, len(expr), ctypes.byref(status))
    if not compiled:
        raise _engine_error(status.value)
    try:
        # the document (and its result) BORROW the source buffer: the
        # local stays referenced until the materialization completes
        # (the parse faces' zero-copy law)
        doc, _keepalive = _parse_data(data)
        try:
            return _evaluate(compiled, doc)
        finally:
            F._lib.yeptris_document_free(doc)
    finally:
        F._lib.yeptris_jmespath_free(compiled)


def _parse_data(data):
    """String text: strict JSON first, YAML otherwise; any other Python
    object rides the JSON dump route. Returns (document, source bytes)
    — the caller keeps the source alive while the document borrows
    it."""
    if isinstance(data, str):
        source = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray, memoryview)):
        source = bytes(data)
    else:
        source = _json_dumps(data).encode("utf-8")
    return _parse_source(source), source


def _parse_source(source: bytes):
    """One document over ``source``: strict JSON first (the lazy-tape
    route), YAML otherwise (the DOM route); an empty YAML stream
    evaluates the null data."""
    status = ctypes.c_int(0)
    doc = F._lib.yeptris_parse_json(source, len(source), ctypes.byref(status))
    if doc:
        return doc
    status = ctypes.c_int(0)
    doc = F._lib.yeptris_parse(source, len(source), ctypes.byref(status))
    if doc:
        if F._lib.yeptris_document_root(doc, 0):
            return doc
        # the YAML stream has no document (yeptris.load answers None
        # there): evaluate the null data
        F._lib.yeptris_document_free(doc)
        return _null_document()
    if status.value == F.OK:
        # a NULL document with OK is yeptris_parse's valid EMPTY stream
        return _null_document()
    msg, line, col = F.last_error()
    raise F._stage_error(status.value, msg or "parse failed", line, col)


def _null_document():
    status = ctypes.c_int(0)
    doc = F._lib.yeptris_parse_json(b"null", 4, ctypes.byref(status))
    if not doc:
        raise F.YeptrisError("jmespath: could not build the null document")
    return doc


def _engine_error(status: int) -> JMESPathError:
    detail, line, col = F.last_error()
    message = detail if not line else "%s at line %d, column %d" % (
        detail, line, col)
    klass = _ERROR_CLASSES.get(status, JMESPathError)
    return klass(message, status=status, line=line, col=col)


def _evaluate(compiled, doc) -> Any:
    """One C pass over the document (a strict-JSON parse evaluates on
    its lazy tape without materializing). The result BORROWS the
    document — materialize it before the document goes."""
    out = ctypes.c_void_p()
    rc = F._lib.yeptris_document_jmespath_eval(doc, compiled,
                                               ctypes.byref(out))
    if rc != F.OK:
        raise _engine_error(rc)
    result = out.value
    if not result:
        raise JMESPathError("jmespath: the evaluator returned no result")
    try:
        return _read_result(result)
    finally:
        F._lib.yeptris_jmes_result_free(result)


# Non-finite floats ride the compact JSON image as the quoted YAML words
# (".inf" / "-.inf" / ".nan") — indistinguishable from a string that
# spells one, so an image carrying any takes the value-tree walk below
_NONFINITE_WORDS = (b'".inf"', b'"-.inf"', b'".nan"')


def _read_result(result) -> Any:
    """The compact JSON image is the result's exact spelling for every
    finite value (the writer's shortest round-trip float printer, exact
    integer text): stdlib's C scanner materializes the WHOLE result in
    one pass — no per-element FFI. Non-finite floats (which the image
    spells as quoted words) and any decode failure take the direct
    value-tree walk, which reads the kinds themselves."""
    length = F._sz(0)
    buf = F._lib.yeptris_jmes_result_json(result, ctypes.byref(length))
    if buf:
        raw = F.read_owned(buf, length.value)
        if not any(word in raw for word in _NONFINITE_WORDS):
            try:
                return _stdlib_json.loads(raw)
            except (ValueError, UnicodeDecodeError, RecursionError):
                pass
    return _materialize_result(result)


def _array_child(result, handle: int, index: int) -> int:
    child = F._lib.yeptris_jmes_array_at(result, handle, index)
    if child == F.JMES_NONE:
        raise JMESPathError(
            "jmespath: result array element %d is missing" % index)
    return child


def _object_member(result, handle: int, index: int, key_p, key_len, val_h):
    rc = F._lib.yeptris_jmes_object_at(
        result, handle, index, ctypes.byref(key_p), ctypes.byref(key_len),
        ctypes.byref(val_h))
    if rc != 1:
        raise JMESPathError(
            "jmespath: result object member %d is missing" % index)
    ln = key_len.value
    key = "" if ln == 0 else ctypes.string_at(key_p, ln).decode("utf-8")
    return key, val_h.value


def _string_of(view) -> str:
    ln = view.str_len
    if ln == 0:
        return ""
    return ctypes.string_at(view.str, ln).decode("utf-8")


def _materialize_result(result) -> Any:
    """The result value tree -> Python: an explicit frame stack, no
    Python recursion (the engine's eval depth guard admits deep
    values)."""
    root = F._lib.yeptris_jmes_result_root(result)
    if root == F.JMES_NONE:
        raise JMESPathError("jmespath: the result has no root value")
    view = F._JmesValue()
    key_p = F._u8p()
    key_len = F._sz(0)
    val_h = ctypes.c_uint32(0)
    # open containers: [is_map, handle, count, value, next_index, key]
    frames: list = []
    handle = root
    while True:
        rc = F._lib.yeptris_jmes_value(result, handle, ctypes.byref(view))
        if rc != F.OK:
            raise JMESPathError(
                "jmespath: reading a result value failed (status %d)" % rc)
        kind = view.kind
        if kind == F.JMES_ARRAY:
            n = view.count
            if n:
                frames.append([False, handle, n, [], 1, None])
                handle = _array_child(result, handle, 0)
                continue
            value: Any = []
        elif kind == F.JMES_OBJECT:
            n = view.count
            if n:
                key, child = _object_member(result, handle, 0, key_p,
                                            key_len, val_h)
                frames.append([True, handle, n, {}, 1, key])
                handle = child
                continue
            value = {}
        elif kind == F.JMES_NULL:
            value = None
        elif kind == F.JMES_BOOL:
            value = view.b == 1
        elif kind == F.JMES_NUMBER:
            value = view.i64 if view.is_int == 1 else view.f64
        elif kind == F.JMES_STRING:
            value = _string_of(view)
        else:
            raise JMESPathError("jmespath: unknown result kind %d" % kind)
        # Deliver the completed value into the open containers; when a
        # container still has children, its next child becomes the
        # handle to visit.
        while frames:
            frame = frames[-1]
            if frame[0]:
                frame[3][frame[5]] = value
            else:
                frame[3].append(value)
            nxt = frame[4]
            if nxt < frame[2]:
                frame[4] = nxt + 1
                if frame[0]:
                    key, handle = _object_member(result, frame[1], nxt,
                                                 key_p, key_len, val_h)
                    frame[5] = key
                else:
                    handle = _array_child(result, frame[1], nxt)
                break
            frames.pop()
            value = frame[3]
        else:
            return value


class JMESPath:
    """The query face as one namespace (the Ruby binding's
    ``Yeptris::JMESPath``): ``JMESPath.search(expression, data)``,
    ``JMESPath.available()``, and the error classes under their short
    names (``JMESPath.SyntaxError`` is ``JMESPathSyntaxError``, and so
    on for the five engine classes)."""

    Error = JMESPathError
    SyntaxError = JMESPathSyntaxError
    UnknownFunctionError = JMESPathUnknownFunctionError
    InvalidArityError = JMESPathInvalidArityError
    InvalidTypeError = JMESPathInvalidTypeError
    InvalidValueError = JMESPathInvalidValueError

    @staticmethod
    def available() -> bool:
        return available()

    @staticmethod
    def search(expression: Any, data: Any) -> Any:
        return search(expression, data)
