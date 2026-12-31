"""The Python CBOR surface (TODO.cbor: the py face of RFC 8949)."""

import yeptris.cbor as cbor

import pytest

pytestmark = pytest.mark.skipif(
    not cbor.available(), reason="the vendored libyeptris predates the CBOR codec"
)

VALUES = [
    None,
    True,
    False,
    0,
    -1,
    2**31,
    -2**31,
    2.5,
    "",
    "text",
    [],
    {},
    {"a": [1, 2.5, None, True, "x"], "b": {"nested": -3}},
    [[[[ "deep" ]]]],
    {"users": [{"id": i, "p": {"q": {"r": "s"}}} for i in range(1, 16)]},
    {"users": [{"id": i, "profile": {"age": i, "preferences": {"theme": "dark"}}} for i in range(1000)]},
]


@pytest.mark.parametrize("value", VALUES, ids=range(len(VALUES)))
def test_round_trip(value):
    assert cbor.load(cbor.dump(value)) == value


def test_canonical_bytes_match_the_reference_vector():
    # {"b": {"nested": -3}, "a": [1, 2.5, null, true, "x"]} — keys sort
    # bytewise (a < b); identical to the Ruby surface's lock
    assert cbor.dump({"b": {"nested": -3}, "a": [1, 2.5, None, True, "x"]}).hex() == (
        "a261618501f94100f6f561786162a1666e657374656422"
    )


def test_insertion_order_without_canonical():
    assert cbor.dump({"b": 1, "a": 2}, canonical=False).hex() == "a2616201616102"


def test_sequence_round_trip():
    items = [1, {"k": "v"}, [True], None, "tail"]
    assert cbor.load_all(cbor.dump_all(items)) == items


def test_empty_sequence_is_valid():
    assert cbor.load_all(b"") == []


def test_truncated_item_raises():
    with pytest.raises(F_parse_error()):
        cbor.load(b"\x1a\x00")


def F_parse_error():
    from yeptris._ffi import ParseError

    return ParseError


def test_dump_rejects_unsafe_types():
    with pytest.raises(Exception):
        cbor.dump(object())


class TestHostStringTyping:
    """#293: a host str shaped like an exponent stays a CBOR text
    string (compat-11 typing: the float law requires the dot and a
    signed exponent)."""

    @pytest.mark.parametrize("s", ["1e0", "10e9", "1.5e2", "2E5"])
    def test_exponent_strings_round_trip(self, s):
        enc = cbor.dump(s)
        assert s.encode() in enc
        assert cbor.load(enc) == s

    def test_issue_repro(self):
        assert cbor.load(cbor.dump("1e0")) == "1e0"
        assert cbor.load(cbor.dump("1.5")) == "1.5"
        assert cbor.load(cbor.dump("hello 1e0 world")) == "hello 1e0 world"

    def test_host_numbers_stay_numeric(self):
        assert cbor.load(cbor.dump(1)) == 1
        assert cbor.load(cbor.dump(1.5)) == 1.5


# --- the wire routes (yeptris#1770): the FFI walk priced the face
# 13.5x behind cbor2 on parse / 7.8x on write; both directions now
# carry a wire route (decode+JSON render+stdlib C scan / plain-tree
# gate+stdlib C dumps+reparse+C encode) that falls back to the
# document walk on anything it cannot represent exactly.


def _walk_bytes(value, canonical=True):
    """The document walk's encoding, bypassing the wire route — the
    byte-parity oracle for every input the route claims."""
    import ctypes

    from yeptris import _dumper, _ffi as F

    doc = _dumper.build_document(value, sort_keys=canonical, schema=F.SCHEMA_11_COMPAT)
    try:
        length = F._sz(0)
        buf = F._lib.yeptris_cbor_encode(doc, 2 if canonical else 0, ctypes.byref(length))
        assert buf
        return F.read_owned(buf, length.value)
    finally:
        F._lib.yeptris_document_free(doc)


WIRE_TREES = [
    None,
    True,
    42,
    -1,
    2**31,
    2.5,
    "",
    "text",
    [],
    {},
    {"a": [1, 2.5, None, True, "x"], "b": {"nested": -3}},
    [[[[ "deep" ]]]],
    {"users": [{"id": i, "profile": {"age": i, "preferences": {"theme": "dark"}}}
               for i in range(50)]},
    {"floats": [0.0, -0.0, 1.5, -1.5, 2.0]},
    {"words": ["yes", "no", "true", "false", "~", "null", "123", "1.5", "1e0",
               "2023-01-02T10:00:00Z", "\n\t", "h'x'", " }]"]},
    {"unicode": ["é", "\U0001F600", " ", ""]},
]


@pytest.mark.parametrize("value", WIRE_TREES, ids=range(len(WIRE_TREES)))
def test_wire_route_matches_the_walk_bytes(value):
    """The route is performance-only for the trees it claims: same
    bytes as the document walk, both profiles."""
    assert cbor.dump(value, canonical=True) == _walk_bytes(value, True)
    assert cbor.dump(value, canonical=False) == _walk_bytes(value, False)
    assert cbor.load(cbor.dump(value)) == value


def test_typed_map_keys_keep_the_document_walk():
    """The gate: json.dumps would coerce int/float/bool/None keys to
    text — those trees must keep the walk's typed encodings."""
    for k, v in [(5, "x"), (1.5, "v"), (True, "z"), (2**31, [1])]:
        tree = {k: v}
        assert cbor.dump(tree) == _walk_bytes(tree)
        assert cbor.load(cbor.dump(tree)) == tree
    # route-independent verdicts (these trees ride the walk on every
    # engine): the null KEY loads since the pending-key sentinel fix
    # (#220 — the walk used to drop the pair); the negative int key
    # the engine decodes the nint key exactly (fixed upstream in v0.6.99)
    # (a1 26...) — the nint key decodes exactly (fixed upstream in v0.6.99)
    tree = {None: "w"}
    assert cbor.dump(tree) == _walk_bytes(tree)
    assert cbor.load(cbor.dump(tree)) == tree
    tree = {-7: [1]}
    assert cbor.dump(tree) == _walk_bytes(tree)
    assert cbor.load(cbor.dump(tree)) == {-7: [1]}


def test_bool_and_null_keys_never_take_the_wire_route():
    """STRICT rejects non-text map keys per the header contract (the
    engine fixed it in v0.6.99 — yeptris#1773); the walk keeps typed
    keys on the lenient route, null included (the #220 sentinel fix)."""
    import ctypes

    import pytest

    from yeptris import _ffi as F
    from yeptris._errors import ParseError

    for key_bytes, key in [(b"\xf5", True), (b"\xf4", False), (b"\xf6", None)]:
        data = b"\xa1" + key_bytes + b"\x02"
        st = ctypes.c_int(0)
        doc = F._lib.yeptris_cbor_decode(data, len(data), 1, ctypes.byref(st))
        assert not doc  # strict rejects the item — the header contract
        if doc:
            F._lib.yeptris_document_free(doc)
        # strict raises through the binding; lenient keeps typed keys —
        # every key form materializes, null included (the #220
        # pending-key sentinel fix; the walk used to drop it)
        with pytest.raises(ParseError):
            cbor.load(data, strict=True)
        assert cbor.load(data) == {key: 2}
    # a text key with the same NAME is legitimate CBOR and still loads
    assert cbor.load(b'\xa1\x64true\x01') == {"true": 1}


def test_exotic_values_keep_the_document_walk():
    """bytes/set/nan-inf/objects never enter the wire route — the
    walk's verdict stands (the CBOR encoder rejects the walk's binary
    tag and non-finite floats with UNSUPPORTED, and the walk has no
    safe form for sets or unknown types)."""
    import datetime

    with pytest.raises(Exception):
        cbor.dump(b"\x01\x02")
    with pytest.raises(Exception):
        cbor.dump({1, 2})
    with pytest.raises(Exception):
        cbor.dump(float("nan"))
    with pytest.raises(Exception):
        cbor.dump(float("inf"))
    with pytest.raises(Exception):
        cbor.dump(object())
    dt = datetime.datetime(2023, 1, 2, 10, 0, 0)
    assert cbor.dump(dt) == _walk_bytes(dt)
    assert cbor.load(cbor.dump(dt)) == "2023-01-02 10:00:00"


def test_walk_key_resolutions_fixed_on_the_wire_route():
    """Two walk fidelity quirks the json wire cannot express — a float
    whose repr carries no dot encoded as a TEXT string (the compat-11
    dot law), and a str shaped like a single-letter psych bool word
    encoded as the CBOR bool (the walk's plain pass on "y"/"n" — as a
    key or a value). The wire route encodes both faithfully; the route
    IS the dump face, so these round-trip now (the walk's own outputs
    would not re-load as themselves)."""
    for v in [1e300, 5e-324, 1e-5]:
        enc = cbor.dump(v)
        assert cbor.load(enc) == v
    tree = {"n": 1, "y": 2, "no": 3}
    assert cbor.load(cbor.dump(tree)) == tree
    assert cbor.load(cbor.dump({"k": "y"})) == {"k": "y"}


def test_non_finite_float_wire_stays_text_like_the_walk():
    """The decode renders bare inf/nan as the walk's diagnostic text —
    the wire route declines at loads and the walk's verdict stands."""
    assert cbor.load(b"\xf9\x7c\x00") == "Infinity"
    assert cbor.load(b"\xf9\x7e\x00") == "NaN"


def test_byte_strings_load_as_the_walk_rendered_them():
    assert cbor.load(b"\x43\x01\x02\x03") == "\x01\x02\x03"
    assert cbor.load(b"\x5f\x44\x01\x02\x03\x04\x43\x05\x06\x07\xff") == \
        "\x01\x02\x03\x04\x05\x06\x07"


def test_wire_route_declines_non_minimal_lengths():
    """STRICT doubles as the route's gate; a non-minimal encoding is
    legal CBOR the walk accepts, so it must keep loading."""
    assert cbor.load(b"\x18\x05") == 5
    with pytest.raises(Exception):
        cbor.load(b"\x18\x05", strict=True)


def test_sequence_faces_keep_parity():
    items = [1, {"k": "v", "n": [True, None]}, [2.5, "x"], None, "tail"]
    enc = cbor.dump_all(items)
    # the sequence is the concatenation of its items (the engine's law)
    assert enc == b"".join(cbor.dump(v) for v in items)
    assert cbor.load_all(enc) == items
    assert cbor.load_all(b"") == []


def test_deep_nesting_walks():
    value = current = {}
    for _ in range(400):
        current["c"] = {}
        current = current["c"]
    current["leaf"] = 1
    assert cbor.load(cbor.dump(value)) == value


def test_cyclic_trees_keep_the_walks_verdict():
    """The gate's pop bound hands a self-referencing tree to the walk
    instead of hanging — the walk's depth cap raises EmitterError, the
    pre-#1770 verdict."""
    from yeptris import _ffi as F

    cyc = [1]
    cyc.append(cyc)
    with pytest.raises(F.EmitterError):
        cbor.dump(cyc)
    cmap = {}
    cmap["self"] = cmap
    with pytest.raises(F.EmitterError):
        cbor.dump(cmap)


class TestNullKeySentinel:
    """#220: the loader's pending-key slot used `is None` as its
    "no key pending" sentinel, so a map pair whose KEY is null
    collided with it — the pair dropped and the map closed empty
    (`load(bytes.fromhex("a1f601"))` answered `{}`)."""

    def test_issue_repro_null_key_pair(self):
        # a1 f6 01 — map(1){ null: 1 }
        assert cbor.load(bytes.fromhex("a1f601")) == {None: 1}

    def test_dump_load_round_trip(self):
        assert cbor.load(cbor.dump({None: 1})) == {None: 1}

    def test_null_key_alongside_string_and_int_keys(self):
        value = {None: 1, "s": "x", 3: 3}
        assert cbor.load(cbor.dump(value)) == value

    def test_null_key_and_null_value(self):
        # a1 f6 f6 — map(1){ null: null }
        assert cbor.load(bytes.fromhex("a1f6f6")) == {None: None}

    def test_null_key_in_a_sequence_round_trip(self):
        items = [{None: 1}, {"a": None}]
        assert cbor.load_all(cbor.dump_all(items)) == items

    def test_typed_keys_in_a_sequence_keep_the_walk(self):
        """The sequence wire route carries the single face's gate: a
        bool/null key rides the render as text ('null') — those items
        must keep the walk's typed keys, not coerce."""
        items = [{None: 1}, {True: 2}, {False: 3}, {"s": "x"}]
        assert cbor.load_all(cbor.dump_all(items)) == items


class TestTypedKeyGate:
    """The wire route's typed-key gate (#249).

    STRICT rejects non-text map keys outright on C v0.6.99+ (yeptris#1773),
    so a STRICT decode can no longer hand back a tree whose render carries
    a coerced key -- and the three whole-render scans that used to catch
    one decided nothing. The gate stays for older engines (probed on the
    LOADED engine, once per process) and for the LENIENT sequence face.
    """

    NON_TEXT = (b"\xa1\xf5\x01", b"\xa1\xf4\x01", b"\xa1\xf6\x01",
                b"\xa1\x01\x02", b"\xa1\x41\x01\x02")

    @staticmethod
    def _text_map(key: bytes, value: bytes = b"\x01") -> bytes:
        """One map with a TEXT key: text(<len>) + the word + the value."""
        assert len(key) < 24
        return b"\xa1" + bytes([0x60 | len(key)]) + key + value

    def test_the_profile_verdict_is_the_engines(self):
        import ctypes

        from yeptris import _ffi as F

        # what the probe claims is exactly what the loaded engine does
        for item in self.NON_TEXT:
            st = ctypes.c_int(0)
            doc = F._lib.yeptris_cbor_decode(item, len(item), cbor.STRICT,
                                             ctypes.byref(st))
            try:
                admitted = bool(doc)
            finally:
                if doc:
                    F._lib.yeptris_document_free(doc)
            assert admitted != cbor._strict_text_key_profile(), item

    def test_a_text_key_named_like_a_word_rides_the_wire_route(self, monkeypatch):
        # legitimate CBOR: the key IS the text "true"/"false"/"null" --
        # the STRICT profile admits it, and json.loads answers the text key
        # (the render scans used to send every one of them to the walk).
        # The native codec (#249) answers these directly (a text key is
        # never the bool/null word); the ctypes wire route -- the path
        # without the extension -- still answers through json.loads.
        for word in (b"true", b"false", b"null"):
            raw = self._text_map(word)
            assert cbor.load(raw) == {word.decode(): 1}
            assert cbor.load(raw, strict=True) == {word.decode(): 1}
        calls = []
        real = cbor._json.loads

        def counting(raw, *a, **kw):
            calls.append(raw)
            return real(raw, *a, **kw)

        monkeypatch.setattr(cbor, "_ext", None)
        monkeypatch.setattr(cbor._json, "loads", counting)
        for word in (b"true", b"false", b"null"):
            raw = self._text_map(word)
            assert cbor.load(raw) == {word.decode(): 1}
            assert cbor.load(raw, strict=True) == {word.decode(): 1}
        assert len(calls) == 6  # every one answered by the wire route

    def test_typed_keys_still_never_take_the_wire_route(self, monkeypatch):
        # the probe being TRUE buys nothing for a typed key: the STRICT
        # decode itself refuses the item, and the walk types the key
        for raw, want in ((b"\xa1\xf5\x01", {True: 1}),
                          (b"\xa1\xf4\x01", {False: 1}),
                          (b"\xa1\xf6\x01", {None: 1}),
                          (b"\xa1\x01\x02", {1: 2}),
                          # a byte-string key renders as the walk's
                          # diagnostic text (pinned: not a text key)
                          (b"\xa1\x41\x01\x02", {"h'01'": 2})):
            assert cbor.load(raw) == want
        for want in ({True: 1}, {None: 1}, {1: 2}):
            assert cbor.dump(want) == _walk_bytes(want)

    def test_the_old_engine_keeps_the_render_gate(self, monkeypatch):
        # an engine whose STRICT profile admits a bool/null key: the
        # render carries the word as text and the walk types the key
        monkeypatch.setattr(cbor, "_strict_text_keys", False)
        assert cbor.load(b"\xa1\xf5\x01") == {True: 1}
        assert cbor.load(b"\xa1\xf6\x01") == {None: 1}
        assert cbor.load(self._text_map(b"true")) == {"true": 1}

    def test_the_sequence_face_gates_a_lenient_typed_key(self):
        # load_all decodes LENIENTLY by default: the gate is the only
        # thing standing between a bool/null key and its text coercion
        assert cbor.load_all(b"\xa1\xf6\x01\xa1\xf5\x02") == [
            {None: 1}, {True: 2}]
        with pytest.raises(Exception):  # STRICT refuses the typed key
            cbor.load_all(b"\xa1\xf6\x01\xa1\xf5\x02", strict=True)
        assert cbor.load_all(self._text_map(b"null") + self._text_map(b"true")) == [
            {"null": 1}, {"true": 1}]


class TestNativeCodec:
    """The native codec (#249): yeptris._native.cbor_load / cbor_dump
    answer the wire route's subset directly; DECLINE hands everything
    else to the ctypes routes unchanged, and the extension-free path
    stands alone."""

    @staticmethod
    def _ext():
        ext = getattr(cbor, "_ext", None)
        if ext is None:
            pytest.skip("the native CBOR codec is not built")
        return ext

    def test_native_answers_the_canonical_documents(self):
        ext = self._ext()
        for value in VALUES:
            enc = cbor.dump(value)
            assert ext.cbor_dump(value, True) == enc
            got = ext.cbor_load(enc)
            if got is not ext.DECLINE:
                assert got == value  # canonical dumps reorder keys; the tree is equal

    def test_native_declines_what_the_routes_own(self):
        ext = self._ext()
        assert ext.cbor_load(b"") is ext.DECLINE
        assert ext.cbor_load(b"\xa1\xf5\x01") is ext.DECLINE      # bool key: the walk types it
        assert ext.cbor_load(b"\x18\x05") is ext.DECLINE           # non-minimal length
        assert ext.cbor_load(b"\xf9\x7c\x00") is ext.DECLINE      # non-finite float
        assert ext.cbor_load(b"\x43\x01\x02\x03") is ext.DECLINE  # byte string
        assert ext.cbor_load(b"\xc0\x61\x61") is ext.DECLINE      # tag
        assert ext.cbor_load(b"\x01\x02") is ext.DECLINE           # trailing bytes
        assert ext.cbor_dump({1: "x"}, True) is ext.DECLINE       # typed key
        assert ext.cbor_dump(float("nan"), True) is ext.DECLINE
        assert ext.cbor_dump(object(), True) is ext.DECLINE
        assert ext.cbor_dump({"a": b"xy"}, True) is ext.DECLINE

    def test_the_codec_without_the_extension(self, monkeypatch):
        monkeypatch.setattr(cbor, "_ext", None)
        for value in VALUES:
            assert cbor.load(cbor.dump(value)) == value

    def test_native_declines_match_the_routes(self, monkeypatch):
        """A declined item rides the ctypes route to the same answer."""
        ext = self._ext()
        cases = [b"\xa1\xf5\x01", b"\xf7", b"\x18\x05", b"\xf9\x7c\x00",
                 b"\x43\x01\x02\x03", b"\x7f\x61\x61\x61\x62\xff"]
        for raw in cases:
            native = ext.cbor_load(raw)
            assert native is ext.DECLINE, raw
            assert repr(cbor.load(raw)) == repr(cbor.load(raw, strict=False))
        # the route's answer for the declined bool-key map
        assert cbor.load(b"\xa1\xf5\x01") == {True: 1}
        assert cbor.load(b"\xf7") == "undefined"

    def test_int64_boundaries_follow_the_ledgers(self):
        # uint64 past int64 loads as the double; nint stays exact
        # through -2^63-1 and turns double beyond
        assert repr(cbor.load(bytes.fromhex("1b8000000000000000"))) == "9.223372036854776e+18"
        assert repr(cbor.load(bytes.fromhex("1bffffffffffffffff"))) == "1.8446744073709552e+19"
        assert repr(cbor.load(bytes.fromhex("3b7fffffffffffffff"))) == "-9223372036854775808"
        assert repr(cbor.load(bytes.fromhex("3b8000000000000000"))) == "-9223372036854775809"
        assert repr(cbor.load(bytes.fromhex("3bffffffffffffffff"))) == "-1.8446744073709552e+19"

    def test_duplicate_map_keys_keep_the_last_value(self):
        assert cbor.load(bytes.fromhex("a2616101616102")) == {"a": 2}

    def test_typed_keys_and_exotic_trees_keep_the_walk(self):
        for tree in ({True: 1}, {None: 1}, {1: 2}, {-7: [1]}, {2**31: [1]}):
            assert cbor.load(cbor.dump(tree)) == tree
