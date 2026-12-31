# yeptris — YAML for Python at libleptris speed

An FFI-based (no C extension) YAML library over
[libyeptris](https://github.com/leptris/yeptris) — the YAML
counterpart of libleptris. PyYAML-compatible semantics, one shared
library, zero compilation at install.

Part of the yeptris program: *the best (multiple dimensions)
YAML/JSON parser/builder ever* — conformance, performance,
safety/hardening, API surfaces, transport correctness, and trust,
held simultaneously, in C, Ruby, Rust, and JS. This binding carries
the PyYAML-compatible surface plus CBOR, tracking every libyeptris
release in lockstep. The achievement program lives in the engine's
PLAN.md ("The best-ever program").

## Install (development)

```sh
# the sibling C checkout: ~/src/leptris/yeptris
cmake -B build -S . -DCMAKE_BUILD_TYPE=Release -DYEPTRIS_BUILD_SHARED=ON
cmake --build build

cd ~/src/leptris/yeptris-py
YEPTRIS_LIB_PATH=../yeptris/build/src/libyeptris.dylib python3 -m pytest
```

Without `YEPTRIS_LIB_PATH` the loader falls back to a vendored
`yeptris/_platform/<tag>/` copy, then to the sibling checkout's
build directory. Any `libyeptris.{so,dylib,dll}` path works.

## Usage

```python
import yeptris
from yeptris import yaml  # PyYAML-compatible surface

yaml.safe_load("name: yeptris\nrating: 10\n")
# {'name': 'yeptris', 'rating': 10}

yaml.safe_load_all("--- 1\n--- two\n")   # lazy generator: [1, 'two']
yaml.safe_dump({"b": 2, "a": [1, "x"]})  # 'a:\n  - 1\n  - x\nb: 2\n'
yaml.safe_dump_all([{"a": 1}, {"b": 2}]) # 'a: 1\n---\nb: 2\n'

yeptris.load("k: v")        # the neutral surface
yeptris.dump({"k": [1, 2]})
yeptris.load_all("--- 1\n--- 2\n")  # every document, as a list
yeptris.dump_all([{"k": 1}, [2]])   # the '---'-separated stream
```

Typing follows PyYAML's SafeLoader (YAML 1.1 implicit typing):
`yes/no/on/off` booleans, `0x`/leading-0/`0b`/sexagesimal integers,
dot-required floats, timestamps with offsets, merge keys, anchor
identity. Every deliberate divergence is pinned by a test.

### Validation

The validate face (libyeptris >= 0.6.59): JSON Schema draft 2020-12
and the YAML schema-family walk over one engine pass — the WHOLE
report every time (diagnostics enumerate every miss, never
first-fail), each a `Diagnostic` dataclass (path segments, keyword,
message, 1-based line/col):

```python
# needs libyeptris >= 0.6.59
from yeptris import yaml

schema = '{"type": "object", "required": ["name"]}'
yaml.validate(b"name: yeptris\n", json_schema=schema)  # []
yaml.is_valid(b"age: 1\n", json_schema=schema)         # False

for d in yaml.validate(b"age: 1\n", json_schema=schema):
    print(d.keyword, d.pointer, d.message, d.line, d.col)
    # required /name missing required property "name" 1 1

s = yaml.compile_schema(schema)  # parse ONCE, validate many
s.is_valid(b"name: x\n")         # True

yaml.safe_load(b"name: x\n", json_schema=schema)  # {'name': 'x'}
try:
    yaml.safe_load(b"age: 1\n", json_schema=schema)  # raises
except yaml.ValidationError as e:
    print(e.diagnostics[0].keyword)  # required
yaml.safe_load(b"a: 1\na: 2\n", validate=True, collect=True)
# ({'a': 2}, [Diagnostic(... duplicate-key ...)]) — the family walk
```

Without `json_schema=`, `validate(data)` runs the schema-family walk:
explicit-tag consistency (spec 10.3) and mapping-key uniqueness by
canonical form (`0o13` and `0xB` are the same key, spec 3.2.1.3);
`schema=` selects `SCHEMA_12_JSON` for the spec 10.2 JSON
productions. A $ref that resolves nowhere is a diagnostic, not an
exception; a stream that does not parse raises the usual load-stage
error. Older engines raise `YeptrisError` (`yeptris.yaml` ships the
feature detection).

The multi-document stream face is PyYAML's law: `load_all`/
`safe_load_all` are lazy generators (nothing parses until iteration;
a bad document raises there), empty documents yield `None`, a
zero-document stream yields nothing, and `safe_load` answers the
first document only — silently, the binding's documented divergence
(PyYAML raises on multi-document input). One pinned divergence
remains: the engine parses a stream in one bulk drain, so an invalid
stream raises at the first iteration with no documents yielded
(PyYAML's per-document parser yields the good prefix first).

## Query, tape, and event faces

Three columnar/streaming faces over the same engine (each
feature-detected — `yeptris.plan.available()` gates on the loaded
libyeptris carrying it):

```python
# needs libyeptris >= 0.6.59 (the faces feature-detect: yeptris.plan.available())
import yeptris.plan

# a plan compiles ONCE from a strict-JSON spec, then walks documents
# (YAML or JSON) in one C pass producing typed columns
plan = yeptris.plan.compile_plan(
    '{"kind":"seq","path":"items","children":['
    '{"name":"id","kind":"int"},{"name":"name","kind":"str"}]}')
result = plan.walk("items:\n  - id: 7\n    name: alpha\n  - id: 8\n    name: beta\n")
result.rows        # 2
result.kinds       # ('int', 'str')
result.column(0)   # [7, 8]        — None at null/missing slots
result.to_rows()   # [{'id': 7, 'name': 'alpha'}, {'id': 8, 'name': 'beta'}]
# the JSON door: plan.walk_tape(yeptris.tape.parse_tape(json_bytes))
```

```python
# needs libyeptris >= 0.6.59 (the faces feature-detect: <mod>.available())
import yeptris.tape

# the compact JSON tape: ONE record per token, strings zero-copy
# spans, numbers record spans only (convert at materialize)
tape = yeptris.tape.parse_tape(b'{"a": [1, 2.5]}')
tape.count            # records, DOC boundary first
tape.kind(3)          # yeptris.tape.KIND_INT
tape.bytes(3)         # b'1' — the raw span
tape.link(1)          # the MAP_OPEN's matching CLOSE
n, ivals, dvals = tape.convert()   # number records -> typed values
```

```python
# needs libyeptris >= 0.6.59 (the faces feature-detect: <mod>.available())
import yeptris.events

# pull: the StAX cursor — the run completes at construction, events
# hand out one at a time (or in bulk batches); strings are COPIED, so
# drained events outlive the puller
with yeptris.events.pull("foo\n") as puller:
    for ev in puller:            # one Event per step
        ev.kind                  # stream_start / document_start / scalar / ...
        ev.value, ev.style, ev.line, ev.col, ev.end_line, ev.end_col

# iterparse: one DOCUMENT's event list per slice (memory bounded by
# the largest document; the stream frames exactly once)
for slice_ in yeptris.events.iterparse("a: 1\n---\nb: 2\n"):
    len(slice_)                  # document one's events, document two's, [stream_end]
```

The engine's schema face (JSON Schema draft 2020-12, one-shot and
compiled) is `yeptris.yaml`'s Validation section above.

## Streaming / async

The chunk faces (issue #253) over the engine's recorder: feed bytes at
ANY split point and drain each document's events as it closes, or read
a stream in chunks with the async generators. Pure asyncio, no
threads; one parse — the events and documents are the one-shot faces'
(identical for every chunk split).

```python
# needs libyeptris >= 0.6.19
import asyncio
import yeptris
import yeptris.events as events

stream = b"a: 1\n---\nb: 2\n"

# 1. the sync chunk feeder (events.Feed): feed any byte split, drain
#    the events of the documents each chunk closed, then finish()
with events.Feed() as feed:
    got = []
    for i in range(0, len(stream), 5):
        got.extend(feed.feed(stream[i:i + 5]))
    got.extend(feed.finish())
[e.value for e in got if e.kind == "scalar"]   # ['a', '1', 'b', '2']

# 2. the async generators: a stream read in chunks (an async file object
#    with `await stream.read(n)`, any async iterable of bytes, a sync
#    file, or a buffer); each yielded document/slice is the sync face's
async def main():
    docs = [d async for d in yeptris.load_all_async(stream)]
    slices = [s async for s in events.aiterparse(stream)]
    return docs, slices

docs, slices = asyncio.run(main())
docs            # [{'a': 1}, {'b': 2}] — safe_load_all's documents
len(slices)     # 3: [stream_start, doc one], doc two, [stream_end]
```

`yeptris.yaml.safe_load_all_async` is the same generator under the
PyYAML-facing name. The chunked route inherits the engine's encoding
gate: UTF-16/32 input raises `ReaderError` exactly as `load_all` does
(`events.aiterparse` carries the incremental head transcode, following
`iterparse`). A rejected document raises the stage error at the
engine's `line:col`; the recorder is freed on every exit path
(generator close and `CancelledError` included).

## TOML and JMESPath faces

Two engine faces (libyeptris >= 0.6.126; each feature-detected —
`yeptris.toml.available()` / `yeptris.jmespath.available()` gate on the
loaded engine carrying the symbols):

```python
# needs libyeptris >= 0.6.126 (the faces feature-detect: <mod>.available())
from yeptris import toml

doc = toml.load('title = "yeptris"\ncount = 42\nratio = 1.5\n'
                'when = 1979-05-27T07:32:00Z\n[server]\nports = [8080, 8443]\n')
doc["count"], doc["when"]      # (42, '1979-05-27T07:32:00Z') — date/times stay strings
doc["server"]["ports"]         # [8080, 8443]
try:
    toml.load("a = +01\n")
except toml.TomlDecodeError as e:   # a ValueError; .line / .col / .status
    assert e.line == 1 and e.col == 5
```

```python
# needs libyeptris >= 0.6.126 (the faces feature-detect: <mod>.available())
from yeptris import jmespath

data = '{"users": [{"name": "alice"}, {"name": "bob"}]}'
jmespath.search("users[*].name", data)            # ['alice', 'bob'] — JSON text (tape route)
jmespath.search("users[?name == 'bob'].name", data)   # ['bob']
jmespath.search("a", {"a": [1, 2]})               # [1, 2] — Python objects via the JSON dump route
# errors: jmespath.JMESPathSyntaxError / JMESPathUnknownFunctionError /
# JMESPathInvalidArityError / JMESPathInvalidTypeError /
# JMESPathInvalidValueError — JMESPathError subclasses with .status/.line/.col
```

The TOML parse face (`toml.h`): `TOML.load(source)` (also
`loads(source)`) parses str, bytes or a file-like into dict / list /
str / int / float / bool; the four TOML date/time kinds are not
coerced — they stay the verbatim literal strings (the engine DOM tags
them `toml:offset-datetime`, `toml:local-datetime`, `toml:local-date`,
`toml:local-time`), and malformed input raises `TomlDecodeError` (a
`ValueError` and a `YeptrisError`) with `.line` / `.col` / `.status`.
The JMESPath query face (`jmespath.h`): string data is strict JSON
first (the engine's lazy-tape route), YAML otherwise (YAML 1.2 core
typing, the first document of the stream); any other Python object
rides `yeptris.json.dumps`.

## Design

One parse, one bulk drain: the record array and string arena are
read in two FFI calls, then a pure-Python walk over the unpacked
records — the FFI tax is O(1) per document, never per event (the
same seam yeptris-ruby rides). The 36-byte record layout is
ABI-pinned in the C header and mirrored in `_ffi.py`.

## Performance

`python3 bench.py` — same-process comparison against PyYAML (pure)
and CSafeLoader/CDumper (libyaml C extensions):

- **load**: 28-39x PyYAML pure, 3.8-6.1x CSafeLoader
- **dump**: ~1.7x PyYAML pure, ~2x behind CDumper (which walks the
  tree entirely in C — a no-C-extension design's ceiling is the
  Python walk itself; the tree raises through ONE
  `yeptris_document_build` call)

Both directions are O(chunks) in FFI calls: loads drain records in
two calls, dumps build through one flat entry array.

## JSON (strict RFC 8259) — `yeptris.json`

`yeptris.json.loads` is json.loads-compatible (values, rejects,
types, `json.JSONDecodeError` — including stdlib's default NaN/
Infinity constant quirk) with two engines behind one contract:

- **native** — the opt-in extension `ext/yeptris_native.c`: a fused
  scan-kernel descent over libyeptris (the same shape as the Ruby
  binding's materializer), with an interned-free key cache sized to the
  document (len/8 slots, a power of two, clamped to 1024 — the fixed
  1024-slot table was 72 KiB zeroed and walked on every parse, 1.4 µs
  of a 142 B document's 2.6 µs). Build it with `YEPTRIS_LIB_PATH` +
  `YEPTRIS_SRC` set (`python3 setup.py build_ext --inplace`); CI builds
  and gates it.
- **strict-ffi** — the default pure path: `yeptris_parse_json` is
  the validator gate, then the columnar value walk converts under
  JSON rules. No C extension, correct everywhere.

`benchmark/json_profile.py` is the referee (order-alternating
interleave vs the C scanner): the native engine runs **0.67-0.87x
json.loads mean (83-85% head-to-head)** on the 144 KB reference
corpus; shape decomposition: int arrays 0.63x, float arrays 0.77x,
long strings 0.85x, unique-key maps 0.95x. The previous pure walk
was ~15x BEHIND — the fused materializer is the entire gap.

`yeptris.json.dumps` is ctypes-only (the native materializer is a
`loads` face): CPython's own C encoder writes the wire — the stdlib wire
IS this route's floor — and the engine
round trip behind the canonical bytes (#141 quoting, #651 floats) runs
only where it changes bytes. When the wire carries no float and the
engine accepts it, the wire already is the canonical text: the strict
tape's own number classification says so exactly, and a once-per-process
probe proves on the loaded engine that every other class spells the
same. That took the dump lane from 0.36x / 0.63x / 0.72x to
0.83x / 0.71x / 0.84x of `json.dumps` on the audit's 142 B / 185 KB /
2.3 MB documents (engine v0.6.112).

yeptris-py#249 then took the encoder's own fixed cost out — `json.dumps`
is not the floor, the ENCODE is: the function builds a `JSONEncoder` per
call and a `_json` C encoder per call, and its circular-reference marker
table costs a dict insert and probe per container. `check_circular` is a
public knob that hands the C encoder a NULL table, which leaves nothing
to reset, so ONE reused C encoder object (probe-verified on the loaded
CPython — any drift keeps the stdlib route and the bytes cannot move)
serves every call. Measured on the same documents (process CPU time,
interleaved pairs): the dump alone 1.20-1.26x at 186 KB / 2.3 MB, 1.75x
at 142 B; the whole `dumps(loads())` generation 1.10-1.11x at 186 KB /
2.3 MB and 1.93x at 142 B. What remains is the C encoder's own walk —
beating THAT from ctypes means replacing the encoder, a C extension.
`benchmark/json_dump_profile.py` is the dump referee
(order-alternating interleave, process CPU time; ungated — the ceiling
is stated, not enforced).

## Installing the native JSON engine (platform wheels)

The release matrix, platform list and engine pin live in
`leptris-runtime.toml` (the runtime SSOT); the shared org release and
smoke workflows in `leptris/.github` build the sdist and every wheel
from it, gate the artifacts, and publish on a version bump.
`yeptris.engine_version()` reports the version of the loaded libyeptris.

`pip install yeptris` on macOS (universal2: arm64 + x86_64), manylinux2014
(x86_64, aarch64, armv7l, i686, ppc64le, s390x; plus riscv64 on
manylinux_2_34+), musllinux_1_2 (x86_64, aarch64, armv7l, i686) and Windows
(win32, win_amd64, win_arm64) installs **platform wheels** that vendor
libyeptris and the native JSON materializer (abi3 — one wheel per platform
serves CPython 3.9+): zero compiler, zero env vars, `yeptris.json.engine()`
is `native` out of the box. Every wheel is release-smoked in a clean
venv before publish. Other platforms install the pure package (the
strict-ffi JSON engine + YAML via libyeptris through the
`YEPTRIS_LIB_PATH` ladder); building the extension from source is
`YEPTRIS_LIB_PATH=... YEPTRIS_SRC=... python3 setup.py build_ext
--inplace`.

| Platform | Wheels | Notes |
| --- | --- | --- |
| Linux x86_64 (glibc) | abi3 | native runner; manylinux2014 |
| Linux aarch64 (glibc) | abi3 | native runner; manylinux2014 |
| Linux i686 (glibc) | abi3 | manylinux2014 container (native 32-bit) |
| Linux armv7l (glibc) | abi3 | manylinux2014; built in the manylinux_2_31_armv7l image, full suite under qemu |
| Linux ppc64le (glibc) | abi3 | manylinux2014; full suite under qemu |
| Linux s390x (glibc) | abi3 | manylinux2014; full suite under qemu |
| Linux riscv64 (glibc) | abi3 | manylinux_2_34+ (no manylinux2014 flavor); full suite under qemu (leptris-py#346's pattern) |
| Linux x86_64 (musl) | abi3 | musllinux_1_2 (Alpine) |
| Linux aarch64 (musl) | abi3 | musllinux_1_2 (Alpine) |
| Linux i686 (musl) | abi3 | musllinux_1_2 (Alpine, native 32-bit) |
| Linux armv7l (musl) | abi3 | musllinux_1_2 (Alpine, qemu) |
| macOS arm64 + x86_64 | abi3 | universal2 (one wheel; both engine slices lipo'd, extension via ARCHFLAGS) |
| Windows x86 | abi3 | `yeptris.dll` rides the wheel (retagged win32; 32-bit Python + Win32 toolchain) |
| Windows x64 + ARM64 | abi3 | `yeptris.dll` rides the wheel (retagged win_amd64 / win_arm64) |
| other platforms | pure + sdist | strict-ffi engine; compiles the vendored source at install |
