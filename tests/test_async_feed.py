"""The async faces and the chunk feeder (yeptris-py#253):

- ``yeptris.events.Feed`` — the sync chunk feeder over the engine's
  recorder (``yeptris_recorder_new_ex`` + ``yeptris_recorder_feed``):
  ``feed(chunk)`` returns the events the chunk closed, ``finish()``
  flushes the trailing document, the context manager frees the
  recorder on every path;
- ``yeptris.load_all_async`` / ``yeptris.yaml.safe_load_all_async`` —
  the async document generator over a stream read in chunks;
- ``yeptris.events.aiterparse`` — ``iterparse`` as an async generator.

Pinned laws:
- Chunk-boundary law: for EVERY split point (and random 2-3 chunk
  splits) the concatenated events equal ``pull(whole_stream)`` and the
  documents equal ``load_all(whole_stream)`` / ``safe_load_all`` — the
  recorder's records are document-aligned, so a chunk boundary never
  reaches a value.
- Slice law: ``aiterparse`` yields the slices ``iterparse`` yields
  (first slice carries STREAM_START; lone STREAM_END slice; a
  zero-document stream yields one [STREAM_START, STREAM_END] slice).
- Capture-then-report: a rejected document yields its PARTIAL slice
  and the next iteration raises (the ``iterparse`` contract).
- Encoding law: the chunked route inherits the engine's gate (UTF-16/32
  input raises ReaderError, as ``load_all`` does); ``aiterparse``
  carries the incremental head transcode (``iterparse``'s front-end).
- Memory law: the recorder is freed on every exit path — normal end,
  generator close, task cancellation, an exception inside the context
  manager.
"""

import asyncio
import io
import random
import threading
import tracemalloc
import typing

import pytest

import yeptris
from yeptris import _ffi as F
from yeptris import events as ev
from yeptris import yaml as pyml
from yeptris.events import Feed, Event, aiterparse, iterparse, pull

# --- corpus (all valid streams: parsed one-shot AND chunked) -----------
CORPUS = [
    ("multi-doc", "a: 1\n---\nb: 2\n---\n- 3\n"),
    ("anchors", "a: &x [1, 2]\nb: *x\n---\nc: 3\n"),
    ("block-scalars", "a: |\n  line one\n  line two\nb: >\n  folded\n  text\n"),
    ("flow", "a: [1, {b: 2}]\n"),
    ("comments", "# c\n\na: 1\n"),
    ("empty-stream", ""),
    ("comments-only", "# only\n"),
    ("markerless", "foo\n"),
    ("explicit-dots", "--- 1\n...\n"),
    ("unicode", "é中文\n---\nk: ✓\n"),
    ("json-doc", '{"a": [1, 2, {"b": null}]}\n'),
    ("merge-keys", "base: &b\n  x: 1\nchild:\n  <<: *b\n  y: 2\n"),
    ("typing", "t: 2001-12-15\ni: 0x10\nb: yes\nf: 1.5\n"),
    ("explicit-tag", "!!str 1\n"),
    ("multiline-quoted", 'a: "x\\ny"\n'),
    ("empty-docs", "---\n---\n"),
]

UTF16_TEXT = "a: 1\n---\nb: 2\n"
UTF16_CASES = [
    ("utf16-le", b"\xff\xfe" + UTF16_TEXT.encode("utf-16-le")),
    ("utf16-be", b"\xfe\xff" + UTF16_TEXT.encode("utf-16-be")),
    ("utf32-le", b"\xff\xfe\x00\x00" + UTF16_TEXT.encode("utf-32-le")),
    ("utf32-be", b"\x00\x00\xfe\xff" + UTF16_TEXT.encode("utf-32-be")),
]


def splits_every(data: bytes):
    """Every 2-chunk split point of ``data``."""
    for i in range(1, len(data)):
        yield [data[:i], data[i:]]


def splits_random(data: bytes, rng: random.Random, n_chunks: int, trials: int):
    """Random 2-3 chunk splits of ``data``."""
    for _ in range(trials):
        cuts = sorted(rng.sample(range(1, len(data)), min(n_chunks - 1, len(data) - 1)))
        bounds = [0] + cuts + [len(data)]
        yield [data[a:b] for a, b in zip(bounds, bounds[1:])]


def ev_key(e: Event):
    return (e.type, e.kind, e.style, e.value, e.anchor, e.tag, e.flow,
            e.explicit, e.implicit, e.line, e.col, e.end_line, e.end_col)


def ev_shape(e: Event):
    """Everything but the marks (the engine's cross-model comparison:
    iterparse's per-document engine restarts line numbering, so marks
    are the one documented difference)."""
    return (e.type, e.kind, e.style, e.value, e.anchor, e.tag, e.flow,
            e.explicit, e.implicit)


def slice_key(sl):
    return [ev_key(e) for e in sl]


def slice_shape(sl):
    return [ev_shape(e) for e in sl]


def feed_events(chunks, schema=F.SCHEMA_11_COMPAT):
    """The whole event stream through a chunk split."""
    out = []
    with Feed(schema) as f:
        for c in chunks:
            out.extend(f.feed(c))
        out.extend(f.finish())
    return out


class _AsyncFile:
    """A minimal async file object: one await per read, serving the
    given chunks in order, then b"". (A real suspension point in every
    read — asyncio.sleep(0) — so cancellation lands inside the read.)"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._i = 0
        self.reads = 0

    async def read(self, size=-1):
        await asyncio.sleep(0)
        self.reads += 1
        if self._i >= len(self._chunks):
            return b""
        c = self._chunks[self._i]
        self._i += 1
        return c


async def _aiter_chunks(chunks):
    for c in chunks:
        await asyncio.sleep(0)
        yield c


_LOOP_OK = None


def _loop_available():
    """asyncio's selector event loop builds its self-pipe from one
    socketpair(AF_UNIX) call. The manylinux2014 i686 container refuses
    that call (ENOSYS), so the async tests cannot construct a loop
    there; they skip while the sync Feed tests in this module still
    run."""
    global _LOOP_OK
    if _LOOP_OK is None:
        try:
            asyncio.new_event_loop().close()
            _LOOP_OK = True
        except OSError:
            _LOOP_OK = False
    return _LOOP_OK


def run(coro):
    if not _loop_available():
        coro.close()
        pytest.skip("asyncio event loop unavailable: socketpair(AF_UNIX) "
                    "raises ENOSYS in this environment (manylinux2014 i686)")
    return asyncio.run(coro)


# --- the sync chunk feeder ----------------------------------------------

def test_feed_matches_pull_one_shot():
    for name, text in CORPUS:
        data = text.encode("utf-8")
        with pull(data) as p:
            expected = [ev_key(e) for e in p]
        with Feed() as f:
            got = [ev_key(e) for e in f.feed(data)]
            got += [ev_key(e) for e in f.finish()]
            assert got == expected, name
            assert f.status()[0] == ev.OK


def test_feed_every_split_point_matches_pull():
    for name, text in CORPUS:
        data = text.encode("utf-8")
        with pull(data) as p:
            expected = [ev_key(e) for e in p]
        for chunks in splits_every(data):
            got = [ev_key(e) for e in feed_events(chunks)]
            assert got == expected, (name, [len(c) for c in chunks])


def test_feed_random_splits_match_pull():
    rng = random.Random(0x253)
    for name, text in CORPUS:
        data = text.encode("utf-8")
        if len(data) < 2:
            continue
        with pull(data) as p:
            expected = [ev_key(e) for e in p]
        for chunks in splits_random(data, rng, 2, 12):
            assert [ev_key(e) for e in feed_events(chunks)] == expected, name
        for chunks in splits_random(data, rng, 3, 12):
            assert [ev_key(e) for e in feed_events(chunks)] == expected, name


def test_feed_events_are_the_pull_event_objects():
    # the recorder model and the pull model hand out the SAME Event
    # shape (the engine's one capture store, capture.c's materialize)
    text = "a: &x !!str 1\nb: *x\nc: |\n  lit\n"
    with pull(text) as p:
        pull_events = list(p)
    with Feed() as f:
        fed = f.feed(text.encode()) + f.finish()
    assert fed == pull_events


def test_feed_str_chunk_is_accepted():
    with Feed() as f:
        evs = f.feed("a: 1\n") + f.finish()
    assert [e.kind for e in evs][:3] == ["stream_start", "document_start",
                                         "mapping_start"]


def test_feed_chunk_type_errors():
    with Feed() as f:
        with pytest.raises(TypeError):
            f.feed(123)


def test_feed_finish_twice_and_feed_after_finish():
    f = Feed()
    try:
        f.feed(b"a: 1\n")
        f.finish()
        with pytest.raises(F.YeptrisError):
            f.feed(b"b: 2\n")
        with pytest.raises(F.YeptrisError):
            f.finish()
    finally:
        f.close()


def test_feed_after_close():
    f = Feed()
    f.close()
    f.close()  # idempotent
    with pytest.raises(F.YeptrisError):
        f.feed(b"a: 1\n")
    with pytest.raises(F.YeptrisError):
        f.status()


# --- the lazy/error contract ---------------------------------------------

def test_feed_rejects_a_bad_stream_at_the_closing_flush():
    bad = b"a: 1\n---\nbad: [\n"
    with pytest.raises(yeptris.ParserError) as syn:
        yeptris.load_all(bad)

    with Feed() as f:
        first = f.feed(b"a: 1\n---\n")
        assert [e.kind for e in first][:2] == ["stream_start", "document_start"]
        # the bad document is still open: nothing closed, nothing raised
        assert f.feed(b"bad: [\n") == []
        # finish() flushes the tail and the engine rejects it there: the
        # error carries the class and engine position load_all raises
        with pytest.raises(yeptris.ParserError) as ei:
            f.finish()
        assert (ei.value.line, ei.value.column) == (syn.value.line,
                                                    syn.value.column)
        assert f.status()[0] == F.ERROR_PARSE
        # terminal: the feed is dead, the same error re-raises
        with pytest.raises(yeptris.ParserError):
            f.feed(b"x: 1\n")


def test_feed_rejects_a_bad_document_at_its_closing_marker():
    # a scanner-clean document that the parser rejects: the --- marker
    # that closes it makes the feed parse and reject it
    with Feed() as f:
        f.feed(b"a: 1\n---\n")
        with pytest.raises(yeptris.ParserError):
            f.feed(b"@reserved\n---\n")
        assert f.status()[0] == F.ERROR_PARSE


def test_feed_rejects_utf16_like_load_all():
    data = b"\xff\xfe" + "a: 1\n".encode("utf-16-le")
    with Feed() as f:
        with pytest.raises(yeptris.ReaderError) as ei:
            f.feed(data)
        assert (ei.value.line, ei.value.column) == (1, 1)
    with pytest.raises(yeptris.ReaderError):
        yeptris.load_all(data)


def test_feed_context_manager_frees_the_recorder_on_exception(counter):
    with pytest.raises(RuntimeError):
        with Feed() as f:
            f.feed(b"a: 1\n")
            raise RuntimeError("boom")
    assert counter.created == 1 and counter.freed == 1


class _RecorderCounter:
    """Wraps ``yeptris._ffi._lib`` so the recorder's allocations and
    frees are counted (the recorder is C memory — tracemalloc cannot
    see it, so the memory law is pinned by counting)."""

    def __init__(self, lib):
        self._lib = lib
        self.created = 0
        self.freed = 0

    def __getattr__(self, name):
        if name in ("yeptris_recorder_new", "yeptris_recorder_new_ex"):
            orig = getattr(self._lib, name)

            def _new(*a):
                self.created += 1
                return orig(*a)

            return _new
        if name == "yeptris_recorder_free":
            orig = self._lib.yeptris_recorder_free

            def _free(handle):
                self.freed += 1
                return orig(handle)

            return _free
        return getattr(self._lib, name)


@pytest.fixture
def counter(monkeypatch):
    c = _RecorderCounter(F._lib)
    monkeypatch.setattr(F, "_lib", c)
    return c


# --- async document face --------------------------------------------------

def test_load_all_async_matches_sync_every_split_point():
    for name, text in CORPUS:
        data = text.encode("utf-8")
        expected = list(pyml.safe_load_all(data))
        for chunks in splits_every(data):
            got = run(_collect_docs(chunks))
            assert got == expected, (name, [len(c) for c in chunks])


async def _collect_docs(chunks):
    return [d async for d in yeptris.load_all_async(_AsyncFile(chunks))]


def test_load_all_async_matches_sync_random_splits():
    rng = random.Random(0xA571)
    for name, text in CORPUS:
        data = text.encode("utf-8")
        if len(data) < 2:
            continue
        expected = list(pyml.safe_load_all(data))
        for chunks in splits_random(data, rng, 3, 8):
            assert run(_collect_docs(chunks)) == expected, name


def test_load_all_async_stream_shapes():
    text = "a: 1\n---\nb: 2\n"
    expected = [{"a": 1}, {"b": 2}]

    async def _from_async_iterable():
        return [d async for d in yeptris.load_all_async(
            _aiter_chunks([b"a: 1\n", b"---\nb: 2\n"]))]

    assert run(_from_async_iterable()) == expected
    # a sync file object (io.BytesIO is an io.IOBase)
    assert run(_collect_docs_syncfile(io.BytesIO(text.encode()))) == expected
    # an in-memory buffer (bytes / str), sliced by chunk_size
    assert run(_collect(yeptris.load_all_async(text, chunk_size=3))) == expected
    assert run(_collect(yeptris.load_all_async(text.encode(),
                                               chunk_size=5))) == expected


async def _collect_docs_syncfile(f):
    return [d async for d in yeptris.load_all_async(f)]


async def _collect(agen):
    return [d async for d in agen]


def test_load_all_async_chunk_size_validation():
    async def _bad():
        return [d async for d in yeptris.load_all_async(b"a: 1", chunk_size=0)]
    with pytest.raises(ValueError):
        run(_bad())


def test_load_all_async_stream_type_error():
    async def _bad():
        return [d async for d in yeptris.load_all_async(12345)]
    with pytest.raises(TypeError):
        run(_bad())


def test_load_all_async_alias_and_exports():
    assert yeptris.safe_load_all_async is yeptris.load_all_async
    assert pyml.safe_load_all_async is yeptris.load_all_async
    assert pyml.load_all_async is yeptris.load_all_async
    assert "load_all_async" in yeptris.__all__
    assert "safe_load_all_async" in yeptris.__all__
    assert "safe_load_all_async" in pyml.__all__


def test_load_all_async_error_law():
    # a bad stream: the same class + position as load_all; the docs of
    # EARLIER chunks were already yielded (the streaming divergence)
    bad = b"a: 1\n---\nbad: [\n"
    with pytest.raises(yeptris.ParserError) as syn:
        yeptris.load_all(bad)

    async def _go():
        out = []
        with pytest.raises(yeptris.ParserError) as ai:
            async for d in yeptris.load_all_async(_AsyncFile([b"a: 1\n---\n", b"bad: [\n"])):
                out.append(d)
        return out, ai.value

    out, err = run(_go())
    assert out == [{"a": 1}]  # the closed document, yielded before the failure
    assert isinstance(err, yeptris.ParserError)
    assert (err.line, err.column) == (syn.value.line, syn.value.column)


def test_load_all_async_utf16_matches_load_all():
    # the engine's chunked route refuses UTF-16/32 input: load_all_async
    # raises the same ReaderError as load_all, at every split point
    for name, data in UTF16_CASES:
        with pytest.raises(yeptris.ReaderError):
            yeptris.load_all(data)
        for chunks in splits_every(data):
            with pytest.raises(yeptris.ReaderError):
                run(_collect(yeptris.load_all_async(_AsyncFile(chunks))))


# --- aiterparse -----------------------------------------------------------

async def _collect_slices(chunks):
    return [s async for s in aiterparse(_AsyncFile(chunks))]


def _one_shot_slices(data):
    return [slice_key(s) for s in run(_collect_slices([data]))]


def test_aiterparse_matches_pull_whole_stream():
    # the concatenated events ARE the whole-stream pull stream (marks
    # included: both are the recorder/pull model's stream-global marks)
    for name, text in CORPUS:
        data = text.encode("utf-8")
        with pull(data) as p:
            expected = [ev_key(e) for e in p]
        got = [ev_key(e) for sl in run(_collect_slices([data])) for e in sl]
        assert got == expected, name


def test_aiterparse_slices_match_iterparse_shape():
    # same slices, same event content; marks excluded (iterparse's
    # docs-local numbering — test_aiterparse_marks_are_stream_global)
    for name, text in CORPUS:
        data = text.encode("utf-8")
        expected = [slice_shape(s) for s in iterparse(data)]
        got = [slice_shape(s) for s in run(_collect_slices([data]))]
        assert got == expected, name


def test_aiterparse_marks_are_stream_global():
    text = "a: 1\n---\nb: 2\n"
    aiter_slices = run(_collect_slices([text.encode()]))
    iter_slices = list(iterparse(text))
    with pull(text) as p:
        pull_doc_starts = [e for e in p if e.kind == "document_start"]
    # the second document carries the stream's (pull's) mark — not
    # iterparse's per-document restart
    assert aiter_slices[1][0] == pull_doc_starts[1]
    assert aiter_slices[1][0].line > 1
    assert iter_slices[1][0].line == 1
    # the stream frame carries the engine's 1:1 marks, not iterparse's 0:0
    assert aiter_slices[0][0].line == 1 and iter_slices[0][0].line == 0


def test_aiterparse_every_split_point_matches_one_shot():
    for name, text in CORPUS:
        data = text.encode("utf-8")
        expected = _one_shot_slices(data)
        for chunks in splits_every(data):
            assert [slice_key(s) for s in run(_collect_slices(chunks))] == \
                expected, (name, [len(c) for c in chunks])


def test_aiterparse_random_splits_match_one_shot():
    rng = random.Random(0x1253)
    for name, text in CORPUS:
        data = text.encode("utf-8")
        if len(data) < 2:
            continue
        expected = _one_shot_slices(data)
        for chunks in splits_random(data, rng, 2, 8):
            assert [slice_key(s) for s in run(_collect_slices(chunks))] == \
                expected, name
        for chunks in splits_random(data, rng, 3, 8):
            assert [slice_key(s) for s in run(_collect_slices(chunks))] == \
                expected, name


def test_empty_stream_yields_nothing_and_the_pair_slice():
    # a zero-chunk stream: no documents; aiterparse yields the lone
    # [stream_start, stream_end] slice (iterparse's zero-document law)
    async def _docs():
        return [d async for d in yeptris.load_all_async(_AsyncFile([]))]

    assert run(_docs()) == []
    slices = run(_collect_slices([]))
    assert len(slices) == 1
    assert [e.kind for e in slices[0]] == ["stream_start", "stream_end"]
    with Feed() as f:
        assert [e.kind for e in f.finish()] == ["stream_start", "stream_end"]


def test_aiterparse_zero_document_stream():
    for text in ("", "# only a comment\n"):
        slices = run(_collect_slices([text.encode()]))
        assert len(slices) == 1
        assert [e.kind for e in slices[0]] == ["stream_start", "stream_end"]


def test_aiterparse_stream_shapes():
    text = "a: 1\n---\nb: 2\n"
    expected = _one_shot_slices(text.encode())

    async def _from_async_iterable():
        return [slice_key(s) async for s in aiterparse(
            _aiter_chunks([b"a: 1\n", b"---\nb: 2\n"]))]

    assert run(_from_async_iterable()) == expected

    async def _from_bytes():
        return [slice_key(s) async for s in aiterparse(text)]

    assert run(_from_bytes()) == expected

    async def _from_sync_file():
        return [slice_key(s) async for s in aiterparse(io.BytesIO(text.encode()))]

    assert run(_from_sync_file()) == expected


def test_aiterparse_matches_iterparse_on_utf16():
    # iterparse transcodes UTF-16/32 at the head; aiterparse carries
    # the same front-end incrementally, so EVERY split point yields
    # the same slices as the one-shot transcode (and iterparse's shape)
    for name, data in UTF16_CASES:
        expected = _one_shot_slices(data)
        shape = [slice_shape(s) for s in iterparse(data)]
        assert [slice_shape(s) for s in run(_collect_slices([data]))] == shape
        for chunks in splits_every(data):
            got = [slice_key(s) for s in run(_collect_slices(chunks))]
            assert got == expected, (name, [len(c) for c in chunks])


def test_aiterparse_utf16_split_surrogate_pair():
    # an astral scalar's surrogate pair split across chunks: the
    # incremental decoder holds the head surrogate
    text = "k: \U0001F600\n---\nx: \U0001F680\n"
    data = b"\xff\xfe" + text.encode("utf-16-le")
    expected = _one_shot_slices(data)
    assert [slice_shape(s) for s in iterparse(data)] == \
        [slice_shape(s) for s in run(_collect_slices([data]))]
    for cut in range(2, len(data)):
        for chunks in ([data[:cut], data[cut:]],):
            got = [slice_key(s) for s in run(_collect_slices(chunks))]
            assert got == expected, cut


def test_aiterparse_midstream_error_yields_partial_slice_then_raises():
    text = "a: 1\n---\nbad: [\n"
    data = text.encode("utf-8")
    iter_slices = []
    with pytest.raises(yeptris.ParserError):
        for s in iterparse(data):
            iter_slices.append([e.kind for e in s])

    async def _go():
        slices = []
        with pytest.raises(yeptris.ParserError):
            async for s in aiterparse(_AsyncFile([data])):
                slices.append([e.kind for e in s])
        return slices

    aiter_slices = run(_go())
    assert aiter_slices == iter_slices
    assert aiter_slices[-1] == ["document_start", "mapping_start", "scalar",
                                "sequence_start"]


def test_aiterparse_first_document_error_carries_stream_start():
    data = b"bad: [\n"
    iter_slices = []
    with pytest.raises(yeptris.ParserError):
        for s in iterparse(data):
            iter_slices.append([e.kind for e in s])

    async def _go():
        slices = []
        with pytest.raises(yeptris.ParserError):
            async for s in aiterparse(_AsyncFile([data])):
                slices.append([e.kind for e in s])
        return slices

    assert run(_go()) == iter_slices
    assert iter_slices[0][0] == "stream_start"


# --- memory: every exit path frees the recorder -------------------------

def test_close_mid_stream_frees_the_recorder(counter):
    async def _go():
        agen = aiterparse(_AsyncFile([b"a: 1\n---\n", b"b: 2\n---\n", b"c: 3\n"]))
        first = await agen.__anext__()
        assert [e.kind for e in first][0] == "stream_start"
        await agen.aclose()

    run(_go())
    assert counter.created == 1 and counter.freed == 1


class _SlowStream:
    """Blocks forever inside ``read`` after the first chunk, so the
    consuming task is cancelled while the generator is suspended at an
    await (not piggy-backing on a chunk boundary)."""

    def __init__(self, first_chunk):
        self._first = first_chunk

    async def read(self, size=-1):
        if self._first is not None:
            c, self._first = self._first, None
            return c
        await asyncio.sleep(3600)
        return b""


def test_cancelled_aiterparse_frees_the_recorder(counter):
    async def _go():
        got = []

        async def _consume():
            async for s in aiterparse(_SlowStream(b"a: 1\n---\n")):
                got.append(s)

        task = asyncio.ensure_future(_consume())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return got

    run(_go())
    assert counter.created == 1 and counter.freed == 1


def test_cancelled_load_all_async_frees_the_recorder(counter):
    async def _go():
        got = []

        async def _consume():
            async for d in yeptris.load_all_async(_SlowStream(b"a: 1\n---\n")):
                got.append(d)

        task = asyncio.ensure_future(_consume())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return got

    run(_go())
    assert counter.created == 1 and counter.freed == 1


def test_async_faces_spawn_no_threads():
    # asyncio only: a chunked load never touches a worker thread (the
    # engine's batch pool is a different face)
    before = threading.active_count()
    run(_collect_docs([b"a: 1\n", b"---\nb: 2\n"]))
    run(_collect_slices([b"a: 1\n", b"---\nb: 2\n"]))
    assert threading.active_count() == before


def test_many_generators_do_not_leak_python_memory():
    data = ("a: 1\n---\n" * 20).encode()

    async def _one():
        return [d async for d in yeptris.load_all_async(_AsyncFile([data]))]

    run(_one())  # warm up
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    for _ in range(30):
        run(_one())
    cur = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    # 30 full streams of Python objects retained would be far larger
    # than this bound; the recorder's C arena is the counted-free test
    assert cur - base < 200_000


# --- the py.typed surface ------------------------------------------------

def test_annotations_are_present():
    for fn in (Feed.feed, Feed.finish, Feed.status, aiterparse,
               yeptris.load_all_async):
        hints = typing.get_type_hints(fn)
        assert "return" in hints
    assert typing.get_type_hints(aiterparse)["schema"] is int
    assert typing.get_type_hints(yeptris.load_all_async)["schema"] is int
    assert typing.get_type_hints(Feed.__init__)["schema"] is int
