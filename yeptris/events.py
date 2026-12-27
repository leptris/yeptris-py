"""The event faces (events.h — TODO.impl/12): the pull model (a
StAX-style cursor; the run completes into the capture at construction,
events hand out one at a time or in bulk batches), iterparse
(document-at-a-time over multi-document streams; one document's events
per slice, memory bounded by the largest document), and the chunk
faces over the recorder (issue #253): ``Feed`` — feed byte chunks at
any split point, drain each chunk's events — and ``aiterparse`` —
``iterparse`` as an async generator over a stream read in chunks.

The engine frames every stream exactly once (``stream_start`` /
``stream_end``) and every document with a ``document_start`` /
``document_end`` pair — marker-less input frames too. iterparse's
first slice carries the synthesized ``stream_start`` ahead of document
one; the stream ends with a lone ``stream_end`` slice (a
zero-document stream yields one [``stream_start``, ``stream_end``]
slice and nothing else).

The C contract only guarantees event strings until the next call, so
the ``Event`` objects own COPIES of their bytes from the moment they
are handed out — a drained ``Event`` list outlives the puller, and a
fed chunk's events outlive the feeder.

These are the SAME event streams the recorder drain
(``_ffi.drain`` — load's route) rides: one parse, four consumption
models (the C-side cross-model corpus check is the proof).
"""

from __future__ import annotations

import ctypes
from collections.abc import AsyncIterator
from dataclasses import dataclass

from . import _ffi as F
from ._stream import DEFAULT_CHUNK, Chunk, StreamLike, achunks

__all__ = ["Event", "Feed", "Iterparse", "Puller", "aiterparse", "available",
           "iterparse", "pull", "OK",
           "STREAM_START", "STREAM_END", "DOCUMENT_START", "DOCUMENT_END",
           "SEQUENCE_START", "SEQUENCE_END", "MAPPING_START", "MAPPING_END",
           "SCALAR", "ALIAS"]

# YeptrisStatus / YeptrisEventType (events.h) — the ints behind kind()
OK = F.OK
STREAM_START = F.STREAM_START
STREAM_END = F.STREAM_END
DOCUMENT_START = F.DOCUMENT_START
DOCUMENT_END = F.DOCUMENT_END
SEQUENCE_START = F.SEQUENCE_START
SEQUENCE_END = F.SEQUENCE_END
MAPPING_START = F.MAPPING_START
MAPPING_END = F.MAPPING_END
SCALAR = F.SCALAR
ALIAS = F.ALIAS

_KIND_NAMES = {
    STREAM_START: "stream_start", STREAM_END: "stream_end",
    DOCUMENT_START: "document_start", DOCUMENT_END: "document_end",
    SEQUENCE_START: "sequence_start", SEQUENCE_END: "sequence_end",
    MAPPING_START: "mapping_start", MAPPING_END: "mapping_end",
    SCALAR: "scalar", ALIAS: "alias",
}

# YeptrisScalarStyle (dom.h): 0 = the non-scalars' unset style
_STYLE_NAMES = {F.STYLE_PLAIN: "plain",
                F.STYLE_SINGLE_QUOTED: "single_quoted",
                F.STYLE_DOUBLE_QUOTED: "double_quoted",
                F.STYLE_LITERAL: "literal",
                F.STYLE_FOLDED: "folded"}


def available() -> bool:
    """Whether the loaded libyeptris carries the pull/iterparse faces."""
    return bool(F.EVENTS_AVAILABLE)


def _require() -> None:
    if not F.EVENTS_AVAILABLE:
        raise F.YeptrisError(
            "the loaded libyeptris has no pull/iterparse faces; this "
            "surface requires a newer engine (set YEPTRIS_LIB_PATH to "
            "a newer build)")


def _span(ptr, length) -> str | None:
    """Copy a borrowed C string (valid until the next call) into a
    Python str — None when the pointer is NULL (the field's absent
    verdict)."""
    if not ptr:
        return None
    return ctypes.string_at(ptr, length).decode("utf-8")


def _slice(arena: bytes, off: int, length: int) -> str | None:
    """One arena span (byte offset + length, the record model's
    layout) into a Python str — None when the span is empty (the
    record materializer's NULL-when-absent twin)."""
    if not length:
        return None
    return arena[off:off + length].decode("utf-8")


def _chunk_bytes(chunk) -> bytes:
    """A fed chunk: bytes (or the usual byte-like/str spellings)."""
    if isinstance(chunk, bytes):
        return chunk
    if isinstance(chunk, str):
        return chunk.encode("utf-8")
    if isinstance(chunk, (bytearray, memoryview)):
        return bytes(chunk)
    raise TypeError("chunk must be bytes (or bytearray/memoryview/str), "
                    "got %s" % type(chunk).__name__)


def _events_from_records(records: bytes, arena: bytes) -> list:
    """One drained record array -> its Event list (the pull model's
    event stream, straight off the recorder's records)."""
    return [Event._from_record(rec, arena)
            for rec in F._RECORD.iter_unpack(records)]


# The message for a status whose last-error channel the feed did not
# write (the chunked route's encoding gate reports through the
# recorder's status/position only).
_STATUS_MESSAGES = {F.ERROR_ENCODING: "invalid input encoding"}


@dataclass(frozen=True)
class Event:
    """One event, copied out of the engine's storage.

    ``type`` is the raw ``YeptrisEventType`` int (the module's
    ``STREAM_START``.. constants); ``kind`` its name ("scalar", ...).
    ``style`` is the scalar's presentation ("plain", "literal", ...) —
    None at the non-scalars. ``value`` is the scalar content or alias
    name (None when empty/absent); ``anchor``/``tag`` the node
    properties (None when absent; the tag is the RESOLVED tag).
    ``flow``/``explicit``/``implicit`` are the ``YEPTRIS_EF_*`` flag
    verdicts; the marks are 1-based, the ``end_*`` col one past the
    node's end token (the engine's #179 libyaml-mark law).
    """

    type: int
    kind: str
    style: str | None
    value: str | None
    anchor: str | None
    tag: str | None
    flow: bool
    explicit: bool
    implicit: bool
    line: int
    col: int
    end_line: int
    end_col: int

    @classmethod
    def _from_raw(cls, raw: F._Event) -> "Event":
        return cls(
            type=int(raw.type),
            kind=_KIND_NAMES.get(raw.type, "scalar"),
            style=_STYLE_NAMES.get(raw.style),
            value=_span(raw.value, raw.value_len),
            anchor=_span(raw.anchor, raw.anchor_len),
            tag=_span(raw.tag, raw.tag_len),
            flow=bool(raw.flow),
            explicit=bool(raw.explicit_marker),
            implicit=bool(raw.implicit),
            line=int(raw.line),
            col=int(raw.col),
            end_line=int(raw.end_line),
            end_col=int(raw.end_col),
        )

    @classmethod
    def _from_record(cls, rec, arena: bytes) -> "Event":
        """One 44-byte recorder record -> an Event: the SAME event the
        pull model hands out (both faces materialize the engine's one
        capture store — capture.c's ``yep_rec_materialize`` is this
        mapping in C), with the strings sliced out of the feed's arena
        copy."""
        etype, style, flags = rec[0], rec[1], rec[2]
        return cls(
            type=int(etype),
            kind=_KIND_NAMES.get(etype, "scalar"),
            style=_STYLE_NAMES.get(style),
            value=_slice(arena, rec[8], rec[9]),
            anchor=_slice(arena, rec[10], rec[11]),
            tag=_slice(arena, rec[12], rec[13]),
            flow=bool(flags & F.EF_FLOW),
            explicit=bool(flags & F.EF_EXPLICIT),
            implicit=bool(flags & F.EF_IMPLICIT),
            line=int(rec[4]),
            col=int(rec[5]),
            end_line=int(rec[6]),
            end_col=int(rec[7]),
        )


class Puller:
    """The pull cursor (``pull`` is the constructor). The whole parse
    completes at construction — a bad stream raises ParseError there,
    naming the position. ``next()`` hands out one ``Event`` (None at
    stream end); ``next_batch(n)`` up to n per call (the FFI shape:
    one crossing, never per event); iterating the puller drains it."""

    def __init__(self, source):
        raise TypeError("construct with pull(data)")

    @classmethod
    def _open(cls, source):
        _require()
        if isinstance(source, str):
            source = source.encode("utf-8")
        elif isinstance(source, (bytearray, memoryview)):
            source = bytes(source)
        puller = cls.__new__(cls)
        puller._buf = source
        puller._closed = False
        puller._raw = F._lib.yeptris_pull_new(source, len(source))
        if not puller._raw:
            raise F.YeptrisError("puller allocation failed")
        status, line, col = puller.status()
        if status != OK:
            puller.close()
            msg = F.last_error()[0]
            raise F._stage_error(status, msg or "parse error", line, col)
        return puller

    def _check_open(self) -> None:
        if self._closed:
            raise F.YeptrisError("the puller is closed")

    def next(self):
        """The next event, or None at stream end."""
        self._check_open()
        raw = F._lib.yeptris_pull_next(self._raw)
        if not raw:
            return None
        return Event._from_raw(raw[0])

    def next_batch(self, max: int) -> list:
        """Up to ``max`` events in ONE crossing ([] at stream end)."""
        self._check_open()
        if max <= 0:
            return []
        out = (F._Event * max)()
        n = int(F._lib.yeptris_pull_next_batch(self._raw, out, max))
        return [Event._from_raw(out[i]) for i in range(n)]

    def status(self):
        """``(status, line, col)`` of the puller's parse."""
        self._check_open()
        line = ctypes.c_uint32(0)
        col = ctypes.c_uint32(0)
        st = int(F._lib.yeptris_pull_status(self._raw, ctypes.byref(line),
                                            ctypes.byref(col)))
        return st, int(line.value), int(col.value)

    def close(self) -> None:
        if not self._closed:
            F._lib.yeptris_pull_free(self._raw)
            self._closed = True

    def __enter__(self) -> "Puller":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __iter__(self) -> "Puller":
        return self

    def __next__(self) -> Event:
        ev = self.next()
        if ev is None:
            raise StopIteration
        return ev

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class Iterparse:
    """Document-at-a-time iteration (``iterparse`` is the
    constructor): each ``next()`` yields ONE document's ``Event`` list
    (the first slice carries the synthesized ``stream_start``; the
    stream ends with a lone ``stream_end`` slice). A parse error
    raises ParseError at that slice."""

    def __init__(self, source):
        raise TypeError("construct with iterparse(data)")

    @classmethod
    def _open(cls, source):
        _require()
        if isinstance(source, str):
            source = source.encode("utf-8")
        elif isinstance(source, (bytearray, memoryview)):
            source = bytes(source)
        it = cls.__new__(cls)
        it._buf = source
        it._closed = False
        it._raw = F._lib.yeptris_iterparse_new(source, len(source))
        if not it._raw:
            raise F.YeptrisError("iterparse allocation failed")
        return it

    def _check_open(self) -> None:
        if self._closed:
            raise F.YeptrisError("the iterparse is closed")

    def status(self):
        """``(status, line, col)`` of the last slice's run."""
        self._check_open()
        line = ctypes.c_uint32(0)
        col = ctypes.c_uint32(0)
        st = int(F._lib.yeptris_iterparse_status(self._raw,
                                                 ctypes.byref(line),
                                                 ctypes.byref(col)))
        return st, int(line.value), int(col.value)

    def __iter__(self) -> "Iterparse":
        return self

    def __next__(self) -> list:
        self._check_open()
        count = ctypes.c_size_t(0)
        raw = F._lib.yeptris_iterparse_next(self._raw, ctypes.byref(count))
        if not raw:
            status, line, col = self.status()
            if status != OK:
                msg = F.last_error()[0]
                raise F._stage_error(status, msg or "parse error",
                                     line, col)
            raise StopIteration
        return [Event._from_raw(raw[i]) for i in range(count.value)]

    def close(self) -> None:
        if not self._closed:
            F._lib.yeptris_iterparse_free(self._raw)
            self._closed = True

    def __enter__(self) -> "Iterparse":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def pull(data) -> Puller:
    """Open the pull cursor over a YAML stream (see ``Puller``)."""
    return Puller._open(data)


def iterparse(data) -> Iterparse:
    """Iterate a YAML stream document by document (see ``Iterparse``)."""
    return Iterparse._open(data)


class Feed:
    """The sync chunk feeder over the engine's recorder
    (``yeptris_recorder_new_ex`` + ``yeptris_recorder_feed``): feed
    byte chunks at ANY split point, drain the events of the documents
    each chunk closed, then ``finish()`` to flush the trailing
    document.

    Chunk-boundary law: the concatenated events of a feed split equal
    ``pull(whole_stream)`` for EVERY split point — the engine's
    stepping parses a document only once its closing ``---``/``...``
    marker (or the final feed) has arrived, so a document's events are
    never split across feeds, and each feed's records are the events
    of whole documents.

    Contract per call (the engine's own): ``feed(chunk)`` returns the
    events this chunk closed and ``finish()`` the trailing document's.
    A REJECTED feed raises the stage error at the engine's 1-based
    ``line:col`` (the class ``load_all`` raises for the same stream);
    a rejected feed is terminal (the engine's status is sticky) and the
    feed is dead — every later call raises the same error. ``status()``
    answers ``(status, line, col)`` of the last feed; ``schema`` is the
    resolve-schema id (``F.SCHEMA_11_COMPAT``, the psych/PyYAML surface,
    by default).

    A chunk does not close a document until a ``---``/``...`` marker
    line arrives or ``finish()`` flushes the tail — so a malformed
    trailing document is rejected by the NEXT chunk that closes it or
    by ``finish()``, not by the chunk that carried the bad bytes.

    (``aiterparse`` and ``load_all_async`` ride the internal
    ``_step`` seam instead: on a rejected feed it also drains the
    failed feed's PARTIAL events, which is what ``iterparse``'s
    capture-then-report slice needs.)

    Encoding: the chunked route inherits the engine's gate — UTF-8
    (BOM stripped by the engine) parses, and a UTF-16/32 BOM rejects
    with ReaderError at 1:1 ("the chunked route cannot decode
    UTF-16/32 input": a surrogate pair split by a chunk boundary has
    nowhere to live), exactly as ``load_all`` does. The async event
    face (``aiterparse``) carries the incremental transcode in Python
    that this route declines to hold.

    Memory: the recorder owns one record array + one string arena,
    reset at every feed; every ``Event`` owns COPIES of its bytes, so
    drained events outlive the feeder. ``close()`` — the context
    manager's exit, and ``__del__`` — frees the recorder on every
    path, exceptions included."""

    def __init__(self, schema: int = F.SCHEMA_11_COMPAT) -> None:
        raw = F._lib.yeptris_recorder_new_ex(schema)
        if not raw:
            raise F.YeptrisError("recorder allocation failed")
        self._raw = raw
        self._closed = False
        self._finished = False      # the final feed was fed
        self._status = OK
        self._line = 0
        self._col = 0
        self._err = None            # the terminal verdict, raised once built

    # ---- the engine seam ------------------------------------------------
    def _step(self, chunk, final: bool) -> tuple:
        """One recorder feed + one bulk drain (the record array and the
        arena, copied to plain bytes). Records the status/position and,
        on a non-OK verdict, the stage error. Never raises for an
        engine verdict — the async faces read ``_err`` and the drained
        buffers together (the capture-then-report contract)."""
        data = _chunk_bytes(chunk)
        self._status = int(F._lib.yeptris_recorder_feed(
            self._raw, data, len(data), 1 if final else 0))
        if final:
            self._finished = True
        self._line = 0
        self._col = 0
        if F.RECORDER_STATUS_AVAILABLE:
            line = ctypes.c_uint32(0)
            col = ctypes.c_uint32(0)
            F._lib.yeptris_recorder_status(self._raw, ctypes.byref(line),
                                           ctypes.byref(col))
            self._line, self._col = int(line.value), int(col.value)
        n = ctypes.c_size_t(0)
        recs = F._lib.yeptris_recorder_records(self._raw, ctypes.byref(n))
        records = (ctypes.string_at(recs, n.value * F.RECORD_SIZE)
                   if n.value else b"")
        alen = ctypes.c_size_t(0)
        arena_p = F._lib.yeptris_recorder_arena(self._raw,
                                                ctypes.byref(alen))
        arena = ctypes.string_at(arena_p, alen.value) if alen.value else b""
        if self._status != OK:
            self._err = self._stage_error(self._status)
        return records, arena

    def _stage_error(self, status: int) -> F.YeptrisError:
        """Engine status -> the taxonomy stage, at the engine's own
        position. The last-error channel's TEXT is used only when the
        channel carries this feed's position: the chunked route's
        encoding gate writes the recorder's status/position and leaves
        the channel alone, so another parse's message must never ride
        this error."""
        msg, tls_line, tls_col = F.last_error()
        if (tls_line, tls_col) != (self._line, self._col):
            msg = ""
        if not msg:
            msg = _STATUS_MESSAGES.get(status, "parse error")
        return F._stage_error(status, msg, self._line, self._col)

    def _check_ready(self) -> None:
        if self._closed:
            raise F.YeptrisError("the feed is closed")
        if self._err is not None:
            raise self._err          # a rejected feed is terminal
        if self._finished:
            raise F.YeptrisError("the feed is finished")

    # ---- the public face ------------------------------------------------
    def feed(self, chunk: Chunk) -> list[Event]:
        """Feed one non-final chunk; the events of the documents this
        chunk closed. Raises the stage error at the engine's line:col
        when the feed was rejected (terminal: the feed is dead)."""
        self._check_ready()
        records, arena = self._step(chunk, False)
        if self._err is not None:
            raise self._err
        return _events_from_records(records, arena)

    def finish(self) -> list[Event]:
        """End of input: the final feed flushing the trailing document.
        Returns its events, or raises the stage error at the engine's
        line:col when the stream was rejected."""
        self._check_ready()
        records, arena = self._step(b"", True)
        if self._err is not None:
            raise self._err
        return _events_from_records(records, arena)

    def status(self) -> tuple[int, int, int]:
        """``(status, line, col)`` of the last feed."""
        if self._closed:
            raise F.YeptrisError("the feed is closed")
        return self._status, self._line, self._col

    def close(self) -> None:
        if not self._closed:
            F._lib.yeptris_recorder_free(self._raw)
            self._closed = True

    def __enter__(self) -> "Feed":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class _Slices:
    """Re-slices a feed's event batches into ``iterparse``'s slices:
    ``[STREAM_START, document one]``, then one slice per document, and
    the stream ends with a lone ``[STREAM_END]`` (a zero-document
    stream yields one ``[STREAM_START, STREAM_END]`` slice and nothing
    else). The recorder's records are document-aligned, so a slice
    never straddles a chunk."""

    def __init__(self) -> None:
        self._pending = []          # the open document's events
        self._stream_start = None   # rides the first slice
        self._emitted = False

    def push(self, batch) -> list:
        """Feed one chunk's events; the slices they completed."""
        out = []
        for ev in batch:
            etype = ev.type
            if etype == STREAM_START:
                self._stream_start = ev
            elif etype == DOCUMENT_END:
                sl = self._pending
                self._pending = []
                sl.append(ev)
                if self._stream_start is not None:
                    sl.insert(0, self._stream_start)
                    self._stream_start = None
                self._emitted = True
                out.append(sl)
            elif etype == STREAM_END:
                if self._pending:       # never on a clean parse
                    self._pending.append(ev)
                    out.append(self._pending)
                    self._pending = []
                elif not self._emitted and self._stream_start is not None:
                    # the zero-document stream: one pair slice
                    out.append([self._stream_start, ev])
                    self._stream_start = None
                else:
                    out.append([ev])
                self._emitted = True
            else:
                self._pending.append(ev)
        return out

    def partial(self) -> list:
        """A rejected document's pending events as ``iterparse``'s
        partial slice (the STREAM_START rides it when no slice was
        emitted yet); [] when nothing is pending."""
        if not self._pending:
            return []
        sl = self._pending
        self._pending = []
        if self._stream_start is not None:
            sl.insert(0, self._stream_start)
            self._stream_start = None
        return sl


async def aiterparse(stream: StreamLike, *,
                     schema: int = F.SCHEMA_11_COMPAT,
                     chunk_size: int = DEFAULT_CHUNK) -> AsyncIterator[list[Event]]:
    """Async twin of :func:`iterparse` (issue #253): read ``stream`` in
    chunks and yield ONE document's ``Event`` list per iteration — the
    slices ``iterparse`` yields over the whole buffer:

      - the first slice carries the synthesized ``stream_start`` ahead
        of document one; the stream ends with a lone ``stream_end``
        slice (a zero-document stream yields one
        ``[stream_start, stream_end]`` slice and nothing else);
      - the concatenated events equal ``pull(whole_stream)`` for EVERY
        chunk split point (the recorder's records are
        document-aligned), and the slices have ``iterparse``'s shape;
      - a rejected document yields its PARTIAL slice first, then the
        next iteration raises the stage error at the engine's
        line:col (capture-then-report, ``iterparse``'s contract);
      - UTF-16/32 input transcodes at the head — ``iterparse``'s
        encoding front-end, carried incrementally here so a surrogate
        pair split across chunks survives (the engine's own chunked
        route declines that state and rejects the BOM).

    Marks are STREAM-GLOBAL (the recorder model's, ``pull``'s): a
    document on line 7 reports line 7. ``iterparse`` runs a fresh
    engine per document, so its marks restart at 1 for every document
    and its ``stream_start``/``stream_end`` carry 0:0 — the engine's
    cross-model check compares event streams without marks for exactly
    this reason (test/events_crosscheck.c). Everything else — kinds,
    values, styles, anchors, tags, flags, slice boundaries — is
    identical.

    ``stream`` may be an async file object (``await stream.read(n)``),
    any async iterable of byte chunks, a sync file-like, or an
    in-memory buffer (``yeptris._stream`` has the full table). Pure
    asyncio, no threads. The recorder is freed on EVERY exit path —
    generator close and ``CancelledError`` included: the cleanup is
    synchronous inside a ``finally``."""
    feed = Feed(schema)
    slices = _Slices()
    try:
        async for chunk in achunks(stream, chunk_size, decode=True):
            batch = _events_from_records(*feed._step(chunk, False))
            for sl in slices.push(batch):
                yield sl
            if feed._err is not None:
                break
        if feed._err is None:
            batch = _events_from_records(*feed._step(b"", True))
            for sl in slices.push(batch):
                yield sl
        if feed._err is not None:
            partial = slices.partial()
            if partial:
                yield partial
            raise feed._err
    finally:
        feed.close()
