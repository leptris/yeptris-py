"""Tagged keys and values (#237): ONE resolution per input, in BOTH
walks and every documented entry point.

The package has two load walks over one engine — the record walk
(`_loader.load_all`, which `yaml.safe_load`/`safe_load_all` and
`yeptris.load_all` ride) and the columnar walk
(`_loader.load_all_columns`, which `yeptris.load` and `each_document`
ride through `_load_all_fast`). #234's scalar-pair step read a key's
tag only when the paired value was NOT a str, so a tagged key resolved
differently by route: `!!binary a2V5: v` answered the base64 TEXT
through `yeptris.load` and `b'key'` through `yaml.safe_load`, and a
mis-shaped `!!int xyz: v` raised ConstructorError in one walk and
answered a plain string key in the other. Same bytes in, two trees out.

Every case below runs BOTH walks and every public entry point and
demands one answer: the same documents, or the same exception class.
PyYAML's SafeLoader is the oracle for the value wherever it answers —
the two places it does not are pinned explicitly at the bottom, where
the walks agree with each other (those belong to the divergence
ledger, not to #237: no route may disagree with another)."""

import datetime as dt

import pytest
import yaml as pyyaml

import yeptris
from yeptris import _loader
from yeptris import yaml as pyml
from yeptris.yaml import ConstructorError, YAMLError

# --- every documented load entry point -------------------------------
# the stream faces answer a document LIST

STREAM_POINTS = [
    ("_loader.load_all", _loader.load_all),                  # the record walk
    ("_loader.load_all_columns", _loader.load_all_columns),  # the columns walk
    ("yeptris.load_all", yeptris.load_all),
    ("yaml.safe_load_all", lambda t: list(pyml.safe_load_all(t))),
    ("yaml.load_all", lambda t: list(pyml.load_all(t))),
]
# the single-document faces answer the FIRST document (their contract:
# `yeptris.load` and `yaml.safe_load` never look past it)
FIRST_DOC_POINTS = [
    ("yeptris.load", yeptris.load),
    ("yaml.safe_load", pyml.safe_load),
    ("yaml.load", pyml.load),
]

# the TOLERANT face: each_document yields (document, error) pairs and
# never raises for a parse-class failure, so its agreement is "same
# documents on success, no document on rejection" — the same verdict
# delivered per its own contract
TOLERANT_POINTS = []
if yeptris._ffi.STREAM_ITER_AVAILABLE and yeptris._ffi.STREAM_FRAMES_AVAILABLE:
    TOLERANT_POINTS.append(
        ("yaml.each_document",
         lambda t: [d for d, e in pyml.each_document(t) if e is None]))

WALKS = [(n, f) for n, f in STREAM_POINTS
         if n in ("_loader.load_all", "_loader.load_all_columns")]


def _outcome(fn, text, single=False):
    """(docs, None) or (None, exception) — the verdict, per entry point.
    A single-document face's answer is wrapped into a one-item list (the
    document may itself be a list, so the flag is explicit, never sniffed)."""
    try:
        docs = fn(text)
        return ([docs], None) if single else (docs, None)
    except Exception as e:  # noqa: BLE001 - the class IS the verdict
        return None, e


def assert_one_answer(text):
    """Every entry point answers the same documents — the stream faces
    the whole list, the single-document faces its first item — or none
    of them do. Returns the agreed document list (None on rejection)."""
    streams = {n: _outcome(f, text) for n, f in STREAM_POINTS}
    firsts = {n: _outcome(f, text, single=True) for n, f in FIRST_DOC_POINTS}
    ok = {n: d for n, (d, e) in {**streams, **firsts}.items() if e is None}
    bad = {n: e for n, (d, e) in {**streams, **firsts}.items() if e is not None}
    if ok and bad:
        raise AssertionError(
            "walk divergence on %r: %s answered %r while %s raised %s: %s"
            % (text, sorted(ok), next(iter(ok.values())), sorted(bad),
               type(next(iter(bad.values()))).__name__,
               next(iter(bad.values()))))
    if bad:
        classes = {type(e) for e in bad.values()}
        assert len(classes) == 1, (
            "the entry points raise different classes on %r: %s"
            % (text, sorted(c.__name__ for c in classes)))
        # the tolerant face agrees in verdict — no document comes out.
        # Its tolerance is for PARSE-class failures (those yield
        # (None, error) pairs); a walk-stage rejection like a
        # constructor error raises there like everywhere else.
        for name, tolerant in TOLERANT_POINTS:
            try:
                yielded = tolerant(text)
            except Exception as e:  # noqa: BLE001
                assert type(e) in classes, (
                    "%s raised %s where the other entry points raise %s on %r"
                    % (name, type(e).__name__,
                       sorted(c.__name__ for c in classes), text))
            else:
                assert yielded == [], (
                    "%s yielded documents where every other entry point "
                    "rejects %r" % (name, text))
        return None
    lists = {n: docs for n, (docs, _e) in streams.items()}
    values = {repr(v) for v in lists.values()}
    assert len(values) == 1, (
        "walk divergence on %r: %s" % (text, {n: repr(v) for n, v in lists.items()}))
    docs = next(iter(lists.values()))
    for name, (got, _e) in firsts.items():
        assert got == [docs[0] if docs else None], (
            "%s answered %r where the stream walks answer %r (first document)"
            % (name, got, docs[:1]))
    for name, tolerant in TOLERANT_POINTS:
        assert tolerant(text) == docs, (
            "%s answered %r where the walks answer %r" % (name, tolerant(text), docs))
    return docs


# --- the tag matrix: (tag, sample) -> the scalar's constructed value

TAG_SAMPLES = [
    ("!!binary", "aGVsbG8=", b"hello"),
    ("!!binary", "aGk=", b"hi"),
    ("!!int", "12", 12),
    ("!!int", "0x1f", 31),
    ("!!int", "1_000", 1000),
    ("!!int", "0o17", 15),
    ("!!int", "007", 7),
    ("!!float", "1.5", 1.5),
    ("!!float", ".inf", float("inf")),
    ("!!str", "12", "12"),
    ("!!str", "true", "true"),
    ("!!bool", "true", True),
    ("!!bool", "yes", True),
    ("!!bool", "on", True),
    ("!!null", "~", None),
    ("!!null", "null", None),
    ("!!timestamp", "2020-01-02", dt.date(2020, 1, 2)),
    ("!!timestamp", "2020-01-02T03:04:05Z",
     dt.datetime(2020, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)),
]

# a mis-shaped explicit tag: the constructor REJECTS it. PyYAML's
# SafeLoader fails the same inputs, letting the raw int()/float()/
# dict-lookup error escape — ConstructorError is the YAMLError-catchable
# form this binding raises instead (pinned in test_errors_taxonomy).
REJECT_SAMPLES = [
    ("!!int", "xyz"),
    ("!!int", "1.5"),
    ("!!float", "xyz"),
    ("!!float", "1.5x"),
    ("!!bool", "notabool"),
]

# the contexts a tagged KEY can sit in
KEY_CONTEXTS = {
    "block": "%s: v\n",
    "flow": "{%s: v}\n",
    "nested": "outer:\n  %s: v\n",
    "nested-flow": "outer: {%s: v}\n",
    "seq-of-maps": "- %s: v\n",
    "set": "!!set\n  %s: ~\n",
    "omap": "!!omap\n- %s: v\n",
    "anchored": "&a %s: v\n",
    "multi-doc": "---\n%s: v\n---\n%s: v\n",
}
VALUE_CONTEXTS = {
    "block": "k: %s\n",
    "flow": "{k: %s}\n",
    "nested": "outer:\n  k: %s\n",
    "seq": "- k: %s\n",
    "anchored": "k: &a %s\nalias: *a\n",
    "multi-doc": "---\nk: %s\n---\nk: %s\n",
}


def _key_docs(context, key, value="v"):
    """The document list a KEY_CONTEXT produces for a constructed key."""
    return {
        "block": [{key: value}],
        "flow": [{key: value}],
        "nested": [{"outer": {key: value}}],
        "nested-flow": [{"outer": {key: value}}],
        "seq-of-maps": [[{key: value}]],
        "set": [{key}],
        "omap": [[(key, value)]],
        "anchored": [{key: value}],
        "multi-doc": [{key: value}, {key: value}],
    }[context]


def _value_docs(context, value):
    return {
        "block": [{"k": value}],
        "flow": [{"k": value}],
        "nested": [{"outer": {"k": value}}],
        "seq": [[{"k": value}]],
        "anchored": [{"k": value, "alias": value}],
        "multi-doc": [{"k": value}, {"k": value}],
    }[context]


def _pyyaml_docs(text):
    return list(pyyaml.safe_load_all(text))


def _columns_walk_surfaces_collection_tags() -> bool:
    """True when the loaded engine carries the collection-tag-text
    surface in the COLUMNS drain. test_load.py pins the same vintage: an
    older engine degrades !!set / !!omap to the plain shapes there, which
    is a documented engine vintage and NOT a #237 verdict — so those two
    contexts are only generated when the surface is present."""
    kinds, _tags, _is_keys, _bools, offs, lens, _pays, _arena, close = \
        yeptris._loader.F.drain_columns(b"!!set {x}", 1)
    try:
        return any(kinds[i] == 8 and lens[i] for i in range(len(kinds)))
    finally:
        close()


VINTAGE_OK = _columns_walk_surfaces_collection_tags()

# the contexts whose COLUMNAR shape rides that surface
KEY_CONTEXT_NAMES = [c for c in KEY_CONTEXTS
                     if c not in ("set", "omap") or VINTAGE_OK]
SWEEP_TEMPLATES = [
    "%s: v\n", "{%s: v}\n", "k: %s\n", "{k: %s}\n", "%s: %s\n",
    "outer:\n  %s: v\n", "outer: {%s: v}\n", "- %s: v\n",
    "a: &x v\n%s: *x\n", "&a %s: v\n", "---\n%s: v\n---\n%s: w\n",
] + (["!!set\n  %s: ~\n", "!!omap\n- %s: v\n"] if VINTAGE_OK else [])


@pytest.mark.parametrize("tag,sample,expected", TAG_SAMPLES, ids=str)
@pytest.mark.parametrize("context", KEY_CONTEXT_NAMES)
def test_tagged_key_agrees_in_every_walk(tag, sample, expected, context):
    """A tagged KEY constructs by its tag's rule in both walks, in every
    context — never its raw text in one route and its value in another."""
    tagged = "%s %s" % (tag, sample)
    text = KEY_CONTEXTS[context] % ((tagged, tagged) if context == "multi-doc"
                                    else tagged)
    docs = assert_one_answer(text)
    assert docs == _key_docs(context, expected)
    assert docs == _pyyaml_docs(text), "PyYAML is the bar for %r" % text


@pytest.mark.parametrize("tag,sample,expected", TAG_SAMPLES, ids=str)
@pytest.mark.parametrize("context", list(VALUE_CONTEXTS))
def test_tagged_value_agrees_in_every_walk(tag, sample, expected, context):
    """The same law on the value side (the control: the pair step's value
    arm carried the same gap, so `k: !!int xyz` answered the raw text)."""
    tagged = "%s %s" % (tag, sample)
    text = VALUE_CONTEXTS[context] % ((tagged, tagged) if context == "multi-doc"
                                      else tagged)
    docs = assert_one_answer(text)
    assert docs == _value_docs(context, expected)
    assert docs == _pyyaml_docs(text), "PyYAML is the bar for %r" % text


@pytest.mark.parametrize("tag,sample", REJECT_SAMPLES, ids=str)
@pytest.mark.parametrize("position", ["key", "value"])
@pytest.mark.parametrize("context", ["block", "flow", "nested"])
def test_misshaped_tag_rejects_in_every_walk(tag, sample, position, context):
    """A tag whose constructor cannot build the scalar is rejected by BOTH
    walks — the pair step used to answer the raw text for a key AND for a
    value while the record walk raised (the !!int half of #237)."""
    tagged = "%s %s" % (tag, sample)
    text = {
        ("key", "block"): "%s: v\n" % tagged,
        ("key", "flow"): "{%s: v}\n" % tagged,
        ("key", "nested"): "outer:\n  %s: v\n" % tagged,
        ("value", "block"): "k: %s\n" % tagged,
        ("value", "flow"): "{k: %s}\n" % tagged,
        ("value", "nested"): "outer:\n  k: %s\n" % tagged,
    }[(position, context)]
    assert assert_one_answer(text) is None
    # the rejection is the taxonomy's ConstructorError, so it catches as
    # yaml.YAMLError AND as the legacy yeptris.ParseError, in both walks
    for _name, walk in WALKS:
        with pytest.raises(ConstructorError):
            walk(text)
        with pytest.raises(YAMLError):
            walk(text)
        with pytest.raises(yeptris.ParseError):
            walk(text)
    # PyYAML rejects the same input (its own constructor failure escapes
    # as the raw int()/float()/dict-lookup error)
    with pytest.raises(Exception):
        pyyaml.safe_load(text)


# the value shapes the pair step branches on, each with its expected
# constructed value — the str:str arm is the one that was the gap
BINARY_KEY_VALUES = [
    ("v", "v"),
    ('"v"', "v"),
    ("!!str v", "v"),
    ("3", 3),
    ("1.5", 1.5),
    ("true", True),
    ("~", None),
    ("2020-01-02", dt.date(2020, 1, 2)),
    ("aGVsbG8=", "aGVsbG8="),       # base64-LOOKING str: must not decode
    ("!!binary aGVsbG8=", b"hello"),  # binary: BOTH sides construct
    ("!custom z", "z"),             # a custom-tagged value (pinned below)
]


@pytest.mark.parametrize("value_text,expected_value", BINARY_KEY_VALUES,
                         ids=lambda v: str(v))
@pytest.mark.parametrize("context", KEY_CONTEXT_NAMES)
def test_binary_key_across_every_value_shape(value_text, expected_value,
                                             context):
    """The #237 shape itself: a !!binary KEY. The pair step read the key's
    tag only when the value was NOT a str, so `!!binary a2V5: v` answered
    the base64 TEXT as the key while `!!binary a2V5: 1` decoded it — one
    input, two trees, by value shape."""
    key = "!!binary a2V5"
    if context == "multi-doc":
        text = "---\n%s: %s\n---\n%s: %s\n" % (key, value_text, key, value_text)
    elif context == "seq-of-maps":
        text = "- %s: %s\n" % (key, value_text)
    elif context == "set":
        text = "!!set\n  %s: %s\n" % (key, value_text)
    elif context == "omap":
        text = "!!omap\n- %s: %s\n" % (key, value_text)
    else:
        text = KEY_CONTEXTS[context] % key
        text = text.replace(": v", ": " + value_text, 1)

    docs = assert_one_answer(text)
    assert docs == _key_docs(context, b"key", expected_value)
    assert yeptris.load(text) == pyml.safe_load(text)


@pytest.mark.parametrize("text,fragment", [
    # the merge gate the old !!binary-value shortcut used to bypass: a
    # merge value must be a mapping, whatever its tag
    ("<<: !!binary aGVsbG8=\nb: 2\n",
     "expected a mapping or list of mappings for merging"),
    ("<<: !!binary aGVsbG8=\n",
     "expected a mapping or list of mappings for merging"),
])
def test_tagged_merge_value_hits_the_merge_gate(text, fragment):
    for _name, walk in WALKS:
        with pytest.raises(ConstructorError, match=fragment):
            walk(text)
    with pytest.raises(pyyaml.constructor.ConstructorError):
        pyyaml.safe_load(text)


def test_binary_key_that_decodes_to_a_merge_key_stays_literal():
    # b'<<' (bytes) is not the str '<<': no merge, in either walk
    text = "!!binary PDw=: 1\n"
    assert assert_one_answer(text) == [{b"<<": 1}]
    assert pyml.safe_load(text) == {b"<<": 1}


@pytest.mark.parametrize("text", [
    "!!binary a2V5: v\n!!binary a2V5: w\n",   # duplicate decoded key
    "!!int 12: v\n12: w\n",                   # tagged and plain collide
    "!!str 12: v\n'12': w\n",                 # explicit !!str collides
])
def test_tagged_keys_collide_like_their_values(text):
    """Two keys that CONSTRUCT to the same value are one key (Python dict
    semantics, PyYAML's too) — so a tagged key cannot survive as a second
    entry by staying its text in one of the walks."""
    assert assert_one_answer(text) == _pyyaml_docs(text)


@pytest.mark.parametrize("tag,sample,expected", [
    # the two places PyYAML's SafeLoader does not answer — pinned so they
    # stay WALK-CONSISTENT (divergence-ledger items, not #237)
    ("!!bool", "y", "y"),       # Psych's single-char bools (PyYAML KeyError)
    ("!custom", "bar", "bar"),  # the carried unhandled-tag gap (PyYAML
                                # raises ConstructorError, we answer text)
], ids=str)
def test_known_parity_gaps_are_at_least_lockstep(tag, sample, expected):
    assert assert_one_answer("%s %s: v\n" % (tag, sample)) == [{expected: "v"}]
    assert assert_one_answer("k: %s %s\n" % (tag, sample)) == [{"k": expected}]
    with pytest.raises(Exception):
        pyyaml.safe_load("%s %s: v\n" % (tag, sample))


@pytest.mark.xfail(strict=True, reason=(
    "engine: the two drains disagree on an UNTAGGED float whose exponent "
    "carries no sign, under SCHEMA_11_COMPAT — the record drain answers "
    "tag STR (PyYAML's own verdict: its float regex requires a signed "
    "exponent) while the columnar drain answers FLOAT. The binding cannot "
    "recover the difference (the columnar drain carries no "
    "explicit-vs-implicit flag), so this class diverges by route until the "
    "engine agrees with itself. Pre-existing on main, where `1e3` already "
    "fails to load through yeptris.load at all"))
@pytest.mark.parametrize("text", [
    "[1e3]\n",              # main: the columnar walk RAISES here
    "[1.5e3]\n",            # main: 1500.0 against the record walk's '1.5e3'
    "[0.4e66]\n",
])
def test_untagged_unsigned_exponent_floats_diverge_by_route(text):
    """The residual, and its cause: NOT a tagged key (no tag is written),
    so it is outside #237's law — but it is still one input answering
    differently by entry point, so it is pinned rather than left silent."""
    assert_one_answer(text)


def test_unsigned_exponent_extreme_length_keeps_pyyamls_answer():
    """The one member of that class this fix moved: at an exponent length
    where the engine's own converter gives up (kind stays STR), the
    columnar walk now constructs inf where it answered the text. The
    bailout threshold is engine- and platform-dependent, so only the
    stable half is pinned — the record walk answers PyYAML's string."""
    text = "[0.4e" + "0" * 120 + "1]\n"
    want = ["0.4e" + "0" * 120 + "1"]
    assert _loader.load_all(text) == [want]
    assert list(pyyaml.safe_load_all(text)) == [want]


def test_engine_leaves_kind_str_for_unconverted_tags():
    """The engine fact behind #237, pinned: an explicitly tagged scalar
    whose own conversion did not run arrives as kind STR *carrying its
    tag* — so a walk must consult the tag, not just the kind. A future
    engine that stops surfacing the tag would reopen the divergence."""
    from yeptris import _ffi as F

    for tagged, want_tag in [("!!binary aGVsbG8=", F.TAG_BINARY),
                             ("!!int xyz", F.TAG_INT),
                             ("!!float xyz", F.TAG_FLOAT)]:
        kinds, tags, is_keys, _bools, _offs, _lens, _pays, _arena, close = \
            F.drain_columns(("%s: v\n" % tagged).encode(), F.SCHEMA_11_COMPAT)
        try:
            key_index = is_keys.index(1)
            assert kinds[key_index] == 5        # _V_STR: no C conversion ran
            assert tags[key_index] == want_tag  # the tag survives
        finally:
            close()


def test_both_walks_agree_on_a_generated_tagged_sweep():
    """Every tag x sample x key/value x context, generated: walk agreement
    is the whole assertion (the value expectations live in the cases
    above). This is the net that catches a shape nobody enumerated."""
    tags = ["!!binary", "!!int", "!!float", "!!str", "!!bool", "!!null",
            "!!timestamp", "!custom"]
    samples = {"!!binary": ["aGVsbG8="], "!!int": ["12", "xyz", "0o17"],
               "!!float": ["1.5", "xyz"], "!!str": ["12", "hello", "true"],
               "!!bool": ["true", "y"], "!!null": ["~"],
               "!!timestamp": ["2020-01-02"], "!custom": ["bar"]}
    for tag in tags:
        for sample in samples[tag]:
            tagged = "%s %s" % (tag, sample)
            for template in SWEEP_TEMPLATES:
                count = template.count("%s")
                text = template % ((tagged,) * count)
                assert_one_answer(text)
