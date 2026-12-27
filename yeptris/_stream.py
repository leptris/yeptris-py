"""The async byte-chunk reader shared by the async faces
(``yeptris.load_all_async`` and ``yeptris.events.aiterparse``).

One reader, every stream shape the caller may hold — asyncio only, no
threads:

  - ``bytes`` / ``bytearray`` / ``memoryview`` / ``str``: one buffer,
    sliced into ``chunk_size`` pieces (so the chunk path is the only
    path);
  - a sync file-like (``io.IOBase``): ``read(chunk_size)`` in a loop
    (it blocks the event loop — the caller's choice, never a thread);
  - an async file-like (``await stream.read(chunk_size)``): the
    coroutine is awaited; an empty result (``b""`` / ``""`` / None)
    is EOF;
  - any async iterable of byte chunks (``async for chunk in stream``).

``decode=True`` prepends the encoding front-end the event faces ride
(``iterparse``'s law — ``encoding/transcode.c``): the head's BOM is
sniffed (an undecided prefix holds until enough bytes arrive, the
engine's own gate), a UTF-16/32 BOM (either endianness) transcodes
INCREMENTALLY to UTF-8, and anything else passes through raw (the
engine strips a UTF-8 BOM itself). The incremental decoder holds a
surrogate pair split across chunks — the state the engine's chunked
route declines to carry (parse/engine.c: "the chunked route cannot
decode UTF-16/32 input") — and a malformed sequence raises the reader
stage (``ReaderError`` at 1:1) exactly where the whole-buffer
transcode does.
"""

from __future__ import annotations

import codecs
import inspect
import io
from collections.abc import AsyncIterable, AsyncIterator
from typing import Awaitable, Protocol, Union

from ._errors import ReaderError

__all__ = ["Chunk", "DEFAULT_CHUNK", "AsyncReadable", "StreamLike", "achunks"]

# 64 KiB: one read per chunk, small enough that a document stream's
# memory stays bounded by the largest document (not the stream).
DEFAULT_CHUNK = 65536

# One fed/streamed chunk: raw bytes or its usual spellings.
Chunk = Union[bytes, bytearray, memoryview, str]


class AsyncReadable(Protocol):
    """An async file-like: ``await stream.read(n)`` yields bytes (or
    str) — an empty/None result is EOF."""

    def read(self, size: int = -1, /) -> Awaitable[Union[bytes, str]]:
        ...


# What the async faces accept as their ``stream``.
StreamLike = Union[
    bytes, bytearray, memoryview, str, io.IOBase,
    AsyncReadable, AsyncIterable[bytes],
]

# encoding/bom.c's table, in its order (UTF-32LE before UTF-16LE: the
# FF FE 00 00 prefix is both). The UTF-8 BOM is only a PREFIX gate
# here — the raw tail passes through and the engine strips it.
_BOM_PATTERNS = (
    b"\xff\xfe\x00\x00",
    b"\xef\xbb\xbf",
    b"\x00\x00\xfe\xff",
    b"\xff\xfe",
    b"\xfe\xff",
)
_TRANSCODE = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def _undecided_head(buf: bytes) -> bool:
    """True while ``buf`` (fewer than 4 bytes) could still complete a
    BOM — the engine's own step_bom_prefix gate."""
    return len(buf) < 4 and any(
        p.startswith(buf) and len(p) > len(buf) for p in _BOM_PATTERNS)


def _sniff_head(buf: bytes):
    """(codec name, BOM length) for a UTF-16/32 head; (None, 0) for
    anything else (UTF-8 BOM or none: raw pass-through)."""
    for bom, enc in _TRANSCODE:
        if buf.startswith(bom):
            return enc, len(bom)
    return None, 0


class _Transcoder:
    """decode=True's front-end: the head BOM sniff (once) and the
    incremental UTF-16/32 -> UTF-8 transcode that follows a UTF-16/32
    BOM. A UTF-8 or BOM-less stream is handed through untouched."""

    def __init__(self) -> None:
        self._head = b""
        self._pending = True  # the head is not decided yet
        self._dec = None      # the incremental decoder once UTF-16/32

    def feed(self, data: bytes, final: bool) -> bytes:
        if self._pending:
            head = self._head + data
            if not final and _undecided_head(head):
                self._head = head
                return b""
            self._pending = False
            enc, bom = _sniff_head(head)
            if enc is None:
                return head
            self._dec = codecs.getincrementaldecoder(enc)("strict")
            data = head[bom:]
            self._head = b""
        if self._dec is None:
            return data
        try:
            text = self._dec.decode(data, final)
        except UnicodeDecodeError:
            # the whole-buffer transcode's verdict (iterparse): the
            # reader stage at 1:1
            raise ReaderError("parse error", 1, 1) from None
        return text.encode("utf-8")


def _as_chunk(data) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    raise TypeError("stream chunks must be bytes or str, got %s"
                    % type(data).__name__)


async def _araw(stream: StreamLike, chunk_size: int) -> AsyncIterator[bytes]:
    """The stream's raw byte chunks, normalized to bytes."""
    if isinstance(stream, (bytes, bytearray, memoryview)):
        data = bytes(stream)
    elif isinstance(stream, str):
        data = stream.encode("utf-8")
    else:
        data = None
    if data is not None:
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]
        return
    if isinstance(stream, io.IOBase):
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                return
            yield _as_chunk(chunk)
    # an async file object has no runtime ABC (io has no AsyncIOBase):
    # the read attribute is the protocol, and its result is awaited
    # only when it is awaitable — a sync read here blocks the loop.
    read = getattr(stream, "read", None)
    if callable(read):
        while True:
            chunk = read(chunk_size)
            if inspect.isawaitable(chunk):
                chunk = await chunk
            if not chunk:
                return
            yield _as_chunk(chunk)
    if isinstance(stream, AsyncIterable):
        async for chunk in stream:
            if chunk:
                yield _as_chunk(chunk)
        return
    raise TypeError(
        "expected bytes, str, a file-like object, or an async iterable of "
        "bytes, got %s" % type(stream).__name__)


async def achunks(stream: StreamLike, chunk_size: int = DEFAULT_CHUNK,
                  *, decode: bool = False) -> AsyncIterator[bytes]:
    """Yield the stream's bytes in chunks (see the module docstring).

    ``decode=True`` adds the UTF-16/32 head transcode (the event
    faces); a UTF-8 or BOM-less stream passes through either way.
    ``chunk_size`` bounds one read of a file-like (a buffer input is
    sliced into pieces of this size)."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    trans = _Transcoder() if decode else None
    async for chunk in _araw(stream, chunk_size):
        if trans is None:
            yield chunk
            continue
        out = trans.feed(chunk, False)
        if out:
            yield out
    if trans is not None:
        out = trans.feed(b"", True)
        if out:
            yield out
