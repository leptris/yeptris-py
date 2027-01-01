"""The typed decode lane (#269): Struct-shaped typed decoding.

The native walk (ext/yeptris_native.c) and the Python fallback share one
descriptor contract; every case runs through both when the extension is
built. msgspec.Struct-shaped semantics: unknown object fields are
ignored, missing required fields and type mismatches raise
ValidationError, malformed JSON raises json.JSONDecodeError.
"""

from __future__ import annotations

import json
import math
from typing import Any, Optional

import pytest

from yeptris import json as yjson


class Pref(yjson.Struct):
    theme: str
    notifications: bool


class Profile(yjson.Struct):
    age: int
    city: str
    preferences: Pref


class User(yjson.Struct):
    id: int
    name: str
    email: str
    profile: Profile


class Users(yjson.Struct):
    users: list[User]


class Header(yjson.Struct):
    created: str
    count: int
    format: str


class Data(yjson.Struct):
    field1: str
    field2: int
    field3: str
    nested: list[str]


class Meta(yjson.Struct):
    source: str
    version: str
    checksum: str


class Rec(yjson.Struct):
    id: int
    timestamp: str
    data: Data
    metadata: Meta


class Dataset(yjson.Struct):
    header: Header
    records: list[Rec]


class Large(yjson.Struct):
    dataset: Dataset


class TreeNode(yjson.Struct):
    value: int
    child: Optional["TreeNode"] = None


class Mixed(yjson.Struct):
    """Every declared scalar/container flavour, plus defaults."""
    i: int
    f: float
    s: str
    b: bool
    n: None
    opt: Optional[int]
    any: Any
    items: list[int]
    table: dict[str, int]
    loose_list: list
    loose_dict: dict
    maybe: Optional[Pref] = None
    tag: str = "default"


def _native_ok() -> bool:
    return getattr(yjson._ext, "json_typed_decode", None) is not None


def _engines():
    out = [("api", lambda data, tp: yjson.decode(data, type=tp))]
    if _native_ok():
        out.append(("decoder", lambda data, tp: yjson.Decoder(tp).decode(data)))
    return out


@pytest.fixture()
def fallback(monkeypatch):
    """The no-extension route: loads() + the Python coercion."""
    monkeypatch.setattr(yjson, "_ext", None)
    return yjson


# --- the Struct declaration itself -----------------------------------------

def test_struct_declaration():
    assert User.__fields__ == ("id", "name", "email", "profile")
    assert Mixed.__fields__[-2:] == ("maybe", "tag")
    assert Mixed.__struct_defaults__ == {"maybe": None, "tag": "default"}
    u = User(1, "A", "a@x", Profile(2, "C", Pref("light", True)))
    assert u.id == 1 and u.name == "A"
    assert u.profile.preferences.theme == "light"
    # slotted: no per-instance __dict__
    assert not hasattr(u, "__dict__")
    assert repr(u) == (
        "User(id=1, name='A', email='a@x', "
        "profile=Profile(age=2, city='C', preferences=Pref(theme='light', notifications=True)))"
    )
    assert u == User(1, "A", "a@x", Profile(2, "C", Pref("light", True)))
    assert u != User(2, "A", "a@x", Profile(2, "C", Pref("light", True)))
    with pytest.raises(TypeError):
        User(1, "A")
    with pytest.raises(TypeError):
        User(id=1, bogus=2)
    with pytest.raises(TypeError):
        User(1, 2, 3, 4, 5)


def test_inheritance_and_defaults():
    class Admin(User):
        level: int
        active: bool = True

    assert Admin.__fields__ == ("id", "name", "email", "profile", "level", "active")
    a = Admin(1, "A", "a@x", Profile(2, "C", Pref("light", True)), 9)
    assert a.level == 9 and a.active is True
    data = (
        '{"id":1,"name":"A","email":"a@x","level":9,'
        '"profile":{"age":2,"city":"C","preferences":{"theme":"light","notifications":true}}}'
    )
    got = yjson.decode(data, type=Admin)
    assert got.level == 9 and got.active is True and got.name == "A"


def test_inherited_and_own_fields():
    class Base(yjson.Struct):
        a: int

    class Child(Base):
        b: str

    assert Child.__fields__ == ("a", "b")


def test_recursive_struct_rejected():
    with pytest.raises(TypeError, match="recursive"):
        yjson.decode('{"value": 1, "child": null}', type=TreeNode)


def test_unsupported_types_rejected():
    import typing

    with pytest.raises(TypeError):
        yjson.decode("{}", type=dict[int, str])
    with pytest.raises(TypeError):
        yjson.decode("1", type=set)
    # a union of two real types has no typed lane
    with pytest.raises(TypeError):
        yjson.decode("1", type=typing.Union[int, str])


# --- scalar / container types -----------------------------------------------

@pytest.mark.parametrize("data,tp,want", [
    ("42", int, 42),
    ("-7", int, -7),
    ("123456789012345678901234567890", int, 123456789012345678901234567890),
    ("1.5", float, 1.5),
    ("1", float, 1.0),
    ("-0.0", float, -0.0),
    ('"hi"', str, "hi"),
    ('"\\u00e9"', str, "\u00e9"),
    ("true", bool, True),
    ("false", bool, False),
    ("null", None, None),
    ("null", Optional[int], None),
    ("3", Optional[int], 3),
    ("[1,2,3]", list[int], [1, 2, 3]),
    ("[]", list[int], []),
    ("[]", list, []),
    ("{}", dict, {}),
    ('{"a":1,"b":2}', dict[str, int], {"a": 1, "b": 2}),
    ("[[1],[2,3]]", list[list[int]], [[1], [2, 3]]),
    ('{"x":[{"y":null}]}', dict[str, list[dict[str, Any]]], {"x": [{"y": None}]}),
])
def test_scalar_and_container_types(data, tp, want):
    for name, fn in _engines():
        assert fn(data, tp) == want, name
    assert yjson.decode(data, type=tp) == want


def test_any_is_the_untyped_loads():
    doc = '{"a": [1, 2.5, null, true, "x"], "b": {"c": {}}}'
    for name, fn in _engines():
        assert fn(doc, Any) == yjson.loads(doc), name
    assert yjson.decode(doc) == yjson.loads(doc)
    assert yjson.Decoder().decode(doc) == yjson.loads(doc)
    assert yjson.Decoder(Any).decode(doc) == yjson.loads(doc)


@pytest.mark.parametrize("data,tp,want", [
    ("NaN", float, float("nan")),
    ("Infinity", float, float("inf")),
    ("-Infinity", float, float("-inf")),
])
def test_float_constants(data, tp, want):
    got = yjson.decode(data, type=tp)
    if math.isnan(want):
        assert math.isnan(got)
    else:
        assert got == want


# --- struct decode ----------------------------------------------------------

USER = (
    '{"id": 1, "name": "User 1", "email": "user1@example.com", '
    '"profile": {"age": 21, "city": "City 1", '
    '"preferences": {"theme": "light", "notifications": false}}}'
)


def test_struct_decode():
    u = yjson.decode(USER, type=User)
    assert type(u) is User and type(u.profile) is Profile
    assert type(u.profile.preferences) is Pref
    assert u.profile.preferences.notifications is False
    assert u == User(1, "User 1", "user1@example.com", Profile(21, "City 1", Pref("light", False)))


def test_unknown_fields_ignored():
    doc = (
        '{"id": 1, "extra": {"deep": [1, 2, 3]}, "name": "A", "email": "a@x", '
        '"more": null, "profile": {"age": 2, "city": "C", "unknown": "x", '
        '"preferences": {"theme": "dark", "notifications": true}}}'
    )
    u = yjson.decode(doc, type=User)
    assert u.name == "A" and u.profile.age == 2
    assert not hasattr(u, "extra")


def test_defaults_fill_missing_fields():
    data = (
        '{"i": 1, "f": 2, "s": "x", "b": true, "n": null, "opt": null, '
        '"any": [1], "items": [], "table": {}, "loose_list": [], "loose_dict": {}}'
    )
    m = yjson.decode(data, type=Mixed)
    assert m.maybe is None and m.tag == "default"
    data2 = data[:-1] + ', "tag": "given", "maybe": {"theme": "x", "notifications": true}}'
    m2 = yjson.decode(data2, type=Mixed)
    assert m2.tag == "given" and m2.maybe.theme == "x"


def test_missing_required_field_raises():
    doc = '{"users": [' + USER + ', {"id": 2, "name": "B", "email": "b@x"}]}'
    with pytest.raises(yjson.ValidationError) as ei:
        yjson.decode(doc, type=Users)
    msg = str(ei.value)
    assert "missing required field 'profile'" in msg
    assert "at $.users[1]" in msg
    assert isinstance(ei.value, ValueError)
    assert ei.value.doc == doc


def test_type_mismatch_raises_with_path_and_pos():
    doc = '{"users": [' + USER + ', {"id": "two", "name": "B", "email": "b@x", "profile": ' \
        '{"age": 1, "city": "C", "preferences": {"theme": "x", "notifications": true}}}]}'
    with pytest.raises(yjson.ValidationError) as ei:
        yjson.decode(doc, type=Users)
    msg = str(ei.value)
    assert "expected int, got str" in msg
    assert "at $.users[1].id" in msg
    assert ei.value.pos == doc.index('"two"')
    assert ei.value.doc == doc


@pytest.mark.parametrize("data,tp,frag", [
    ('"x"', int, "expected int, got str"),
    ("1.5", int, "expected int, got float"),
    ("true", int, "expected int, got bool"),
    ("null", int, "expected int, got null"),
    ("1", bool, "expected bool, got int"),
    ("1", str, "expected str, got int"),
    ("1", list[int], "expected list, got int"),
    ("1", dict[str, int], "expected dict, got int"),
    ('[1]', Pref, "expected object, got list"),
    ("1", None, "expected null, got int"),
    ("null", Optional[Pref], None),
    ("NaN", int, "expected int"),
    ("[]", Optional[Pref], "expected object, got list"),
])
def test_mismatch_messages(data, tp, frag):
    if frag is None:
        assert yjson.decode(data, type=tp) is None
        return
    with pytest.raises(yjson.ValidationError) as ei:
        yjson.decode(data, type=tp)
    assert frag in str(ei.value)


def test_mismatch_wins_over_escaped_key_and_nested_path():
    doc = '{"profile": {"age": "old", "city": "C", "preferences": {"theme": "t", "notifications": null}}}'
    with pytest.raises(yjson.ValidationError) as ei:
        yjson.decode(doc, type=User)
    # the first failure is the age field
    assert "at $.profile.age" in str(ei.value)


def test_escaped_key_matches_field():
    doc = '{"\\u0069d": 7, "name": "A", "email": "a@x", ' \
          '"profile": {"age": 2, "city": "C", "preferences": {"theme": "t", "notifications": true}}}'
    u = yjson.decode(doc, type=User)
    assert u.id == 7


def test_whitespace_and_bytes_input():
    doc = '  { "id" : 1 , "name" : "A" , "email" : "a@x" ,\n "profile" : { "age" : 2 , "city" : "C" ,' \
          ' "preferences" : { "theme" : "t" , "notifications" : true } } }  '
    want = User(1, "A", "a@x", Profile(2, "C", Pref("t", True)))
    assert yjson.decode(doc, type=User) == want
    assert yjson.decode(doc.encode(), type=User) == want


def test_malformed_json_raises_json_decode_error():
    for bad in ('{"a":', '{"a": 1,}', '[1,]', '', '{', USER + ' x', USER + ' 1',
                '{"id": 1, }', '{"id": 1 "name": "x"}'):
        with pytest.raises(json.JSONDecodeError):
            yjson.decode(bad, type=User)
    with pytest.raises(json.JSONDecodeError) as ei:
        yjson.decode('{"id": 1, }', type=User)
    assert ei.value.doc == '{"id": 1, }'
    # the error position is loads()' own: the same grammar walk
    with pytest.raises(json.JSONDecodeError) as want:
        yjson.loads('{"id": 1, }')
    assert ei.value.pos == want.value.pos
    # a struct with a missing field reports the schema gap first (msgspec
    # does the same: ValidationError beats the trailing-garbage error)
    with pytest.raises(yjson.ValidationError):
        yjson.decode('{"id": 1} x', type=User)


def test_key_syntax_error_inside_struct():
    for bad in ('{id: 1}', '{"id" 1}', '{"id": 1 "name": "x"}'):
        with pytest.raises(json.JSONDecodeError):
            yjson.decode(bad, type=User)


def _medium_users_doc(n=1000):
    users = [
        {
            "id": i + 1,
            "name": f"User {i}",
            "email": f"user{i}@example.com",
            "profile": {
                "age": 21 + (i % 30),
                "city": "City",
                "preferences": {
                    "theme": "dark" if i else "light",
                    "notifications": False,
                },
            },
        }
        for i in range(n)
    ]
    return json.dumps({"users": users})


def test_typed_decode_of_the_medium_fixture():
    doc = _medium_users_doc()
    data = yjson.Decoder(Users).decode(doc)
    assert len(data.users) == 1000
    assert data.users[0].id == 1 and data.users[0].profile.age == 21
    assert data.users[0].profile.preferences.notifications is False
    assert data.users[1].profile.preferences.theme == "dark"
    plain = yjson.loads(doc)
    assert data.users[0].email == plain["users"][0]["email"]


def test_native_and_fallback_agree(monkeypatch):
    if not _native_ok():
        pytest.skip("native extension not built")
    doc_user = USER
    doc_users = '{"users": [' + USER + ']}'
    doc_extra = (
        '{"id": 1, "name": "A", "email": "a@x", "profile": {"age": 2, "city": "C", '
        '"preferences": {"theme": "t", "notifications": true}}, "extra": [1,2]}'
    )
    native = (
        yjson.decode(doc_user, type=User),
        yjson.decode(doc_users, type=Users),
        yjson.decode(doc_extra, type=User),
        yjson.Decoder(Users).decode(doc_users),
    )
    monkeypatch.setattr(yjson, "_ext", None)
    fallback = (
        yjson.decode(doc_user, type=User),
        yjson.decode(doc_users, type=Users),
        yjson.decode(doc_extra, type=User),
        yjson.Decoder(Users).decode(doc_users),
    )
    assert fallback == native


def test_fallback_matches_native_on_errors(fallback):
    bad_type = '{"users": [' + USER + ', {"id": "x", "name": "B", "email": "b@x", "profile": ' \
        '{"age": 1, "city": "C", "preferences": {"theme": "x", "notifications": true}}}]}'
    with pytest.raises(yjson.ValidationError) as fbref:
        yjson.decode(bad_type, type=Users)
    assert "expected int, got str - at $.users[1].id" in str(fbref.value)

    missing = '{"users": [{"id": 1, "name": "B", "email": "b@x"}]}'
    with pytest.raises(yjson.ValidationError) as fbmiss:
        yjson.decode(missing, type=Users)
    assert "missing required field 'profile' - at $.users[0]" in str(fbmiss.value)

    with pytest.raises(json.JSONDecodeError):
        yjson.decode('{"a":', type=Users)


def test_fallback_scalars_and_containers(fallback):
    assert yjson.decode("[1, 2, 3]", type=list[int]) == [1, 2, 3]
    assert yjson.decode('{"a": 1}', type=dict[str, int]) == {"a": 1}
    assert yjson.decode("1", type=float) == 1.0
    assert yjson.decode("null", type=Optional[int]) is None
    with pytest.raises(yjson.ValidationError):
        yjson.decode("1.5", type=int)


def test_plain_class_annotations_without_future_import():
    """A Struct compiled from source with no `from __future__ import
    annotations`, exec'd into an ad-hoc namespace (never in sys.modules).

    Two compiler modes, two resolver paths:
      * dont_inherit=False: this module's future flag leaks into the
        compiled class, so 3.9-3.13 hand the metaclass string annotations
        and typing.get_type_hints raises KeyError (3.9 looks __module__
        up in sys.modules by name) -- the resolver must evaluate the
        strings itself.
      * dont_inherit=True: on 3.14 annotations are lazy regardless
        (PEP 649): the metaclass sees __annotate_func__, not
        __annotations__, and must read the field names before
        type.__new__ consumes it.
    """
    src = (
        "from yeptris.json import Struct\n"
        "class Lazy(Struct):\n"
        "    id: int\n"
        "    name: str = 'x'\n"
        "    tags: list[str] = None\n"
    )
    for dont_inherit in (False, True):
        ns = {"__name__": "lazy_fixture"}
        exec(compile(src, "<lazy>", "exec", dont_inherit=dont_inherit), ns)
        Lazy = ns["Lazy"]
        assert Lazy.__fields__ == ("id", "name", "tags")
        assert Lazy.__struct_defaults__ == {"name": "x", "tags": None}
        inst = Lazy(5)
        assert not hasattr(inst, "__dict__")
        v = yjson.decode('{"id": 7}', type=Lazy)
        assert (v.id, v.name, v.tags) == (7, "x", None)
        v2 = yjson.decode('{"id": 8, "tags": ["a", "b"]}', type=Lazy)
        assert (v2.id, v2.name, v2.tags) == (8, "x", ["a", "b"])
        with pytest.raises(yjson.ValidationError):
            yjson.decode('{"id": "no"}', type=Lazy)


def test_decoder_caches_the_schema():
    class Point(yjson.Struct):
        x: int
        y: int

    dec = yjson.Decoder(Point)
    assert "x" in dec._spec[2][0][0]
    p = dec.decode('{"x": 1, "y": 2}')
    assert p == Point(1, 2)
    assert dec.decode(b'{"x": 3, "y": 4}') == Point(3, 4)
    assert dec.type is Point


def test_decoder_decode_is_the_bound_c_callable():
    """NDJSON lane: Decoder.decode is the C METH_O callable bound to the
    compiled schema when the extension carries typed_decoder (no Python
    frame per line); the fallback path still decodes."""
    if not _native_ok():
        pytest.skip("native extension not built")
    dec = yjson.Decoder(User)
    if getattr(yjson._ext, "typed_decoder", None) is not None:
        assert type(dec.decode).__name__ == "builtin_function_or_method"
    assert dec.decode(USER).name == "User 1"
    any_dec = yjson.Decoder()
    assert any_dec.decode('{"a": 1}') == {"a": 1}


def test_decoded_instances_are_gc_tracked():
    import gc

    u = yjson.decode('{"users": [' + USER + ']}', type=Users)
    assert gc.is_tracked(u)
    assert gc.is_tracked(u.users[0])
    assert gc.is_tracked(u.users[0].profile)
