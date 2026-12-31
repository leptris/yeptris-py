"""The JMESPath query face (jmespath.h, engine #1945; C 0.6.126+):
`JMESPath.search(expression, data)` over a JSON or YAML string/bytes or
a Python object through the JSON dump route. Skipped cleanly when the
loaded engine lacks the face.
"""

import ctypes
import os
import re
from pathlib import Path

import pytest

from yeptris import ParseError, YeptrisError
from yeptris import _ffi as F
from yeptris import jmespath as jp
from yeptris.jmespath import (
    JMESPath,
    JMESPathError,
    JMESPathInvalidArityError,
    JMESPathInvalidTypeError,
    JMESPathInvalidValueError,
    JMESPathSyntaxError,
    JMESPathUnknownFunctionError,
    search,
)

pytestmark = pytest.mark.skipif(
    not jp.available(),
    reason="the loaded libyeptris predates the JMESPath face (jmespath.h)")

JSON = (
    '{"foo":{"bar":[1,2,3],"baz":"qux"},'
    '"list":[{"a":1,"b":"x"},{"a":4,"b":"y"},{"a":10,"b":"z"}],'
    '"n":-3,"f":1.5,"s":"héllo","t":true,"z":null}'
)


def test_capability_probe():
    assert jp.available() is True
    assert F.JMESPATH_AVAILABLE is True
    assert JMESPath.available() is True


def test_field_paths_projections_filters_and_pipes_over_json_text():
    assert search("foo.bar", JSON) == [1, 2, 3]
    assert search("foo.bar[0]", JSON) == 1
    assert search("foo.nope", JSON) is None
    assert search("list[*].a", JSON) == [1, 4, 10]
    assert search("list[?a > `2`].b", JSON) == ["y", "z"]
    assert search("list[*].a | [1]", JSON) == 4
    assert search("list[*].{name: b, value: a}", JSON) == [
        {"name": "x", "value": 1},
        {"name": "y", "value": 4},
        {"name": "z", "value": 10},
    ]
    assert search("sort_by(list, &a)[].b", JSON) == ["x", "y", "z"]
    assert JMESPath.search("foo.bar", JSON) == [1, 2, 3]


def test_returns_the_json_six_kinds_with_exact_types():
    assert search("n", JSON) == -3
    assert type(search("n", JSON)) is int
    assert search("f", JSON) == 1.5
    assert type(search("f", JSON)) is float
    assert search("s", JSON) == "héllo"
    assert search("t", JSON) is True
    assert search("z", JSON) is None
    assert search("missing", JSON) is None
    assert search("foo.bar", JSON) == [1, 2, 3]
    assert type(search("foo.bar", JSON)) is list
    assert type(search("foo", JSON)) is dict


def test_preserves_object_member_order_and_loads_empty_containers():
    assert list(search("@", '{"b":1,"a":2}').keys()) == ["b", "a"]
    assert search("e", '{"e":[],"o":{}}') == []
    assert search("o", '{"e":[],"o":{}}') == {}


def test_evaluates_over_a_yaml_string():
    yaml = (
        "server:\n"
        "  host: localhost\n"
        "  ports:\n"
        "    - 8080\n"
        "    - 8443\n"
        "users:\n"
        "  - name: alice\n"
        "    admin: true\n"
        "  - name: bob\n"
        "    admin: false\n"
    )
    assert search("server.host", yaml) == "localhost"
    assert search("server.ports[1]", yaml) == 8443
    assert search("users[?admin].name", yaml) == ["alice"]


def test_parses_text_as_strict_json_first_yaml_otherwise():
    # valid JSON: JSON typing (1e3 is a number)
    assert search("@", "123") == 123
    assert search("@", '"123"') == "123"
    assert search("@", "1e3") == 1000.0
    # not strict JSON: YAML (plain scalar, flow-with-comment)
    assert search("@", "hello") == "hello"
    assert search("@", "a: 1\nb: [x, y]\n") == {"a": 1, "b": ["x", "y"]}
    # the YAML leg uses the first document of a stream
    assert search("@", "a: 1\n---\nb: 2\n") == {"a": 1}
    # an empty YAML stream is None (the null data)
    assert search("@", "") is None
    assert search("a", "") is None
    # bytes are text too
    assert search("a", b'{"a": 7}') == 7
    assert search("a", b"a: 7\n") == 7


def test_evaluates_a_python_object_through_the_json_dump_route():
    data = {"ids": [1, 2, 3], "name": "alpha", "ok": True, "nil": None,
            "sub": {"x": 1.5}}
    assert search("ids", data) == [1, 2, 3]
    assert search("sub.x", data) == 1.5
    assert search("@", data) == data
    assert search("@", [1, {"a": [True, None]}]) == [1, {"a": [True, None]}]
    assert search("@", 42) == 42
    assert search("@", None) is None


def test_returns_non_finite_floats_from_a_yaml_document_as_floats():
    assert isinstance(search("a", "a: 1e400\n"), float)
    assert search("a", "a: 1e400\n") == float("inf")
    assert search("a", "a: -1e400\n") == -float("inf")
    nan = search("a", "a: .nan\n")
    assert isinstance(nan, float) and nan != nan


def test_non_finite_results_and_strings_spelling_the_words_coexist():
    # a JSON-input overflow produces a non-finite result; a string that
    # merely spells the word stays a string (the result image spells
    # both ".inf" — the value tree decides)
    assert search("sum(@)", "[1e308, 1e308]") == float("inf")
    assert search("@", {"v": ".inf"}) == {"v": ".inf"}
    assert search("@", ["-.inf", ".nan"]) == ["-.inf", ".nan"]
    mixed = search("@", "a: [.inf, 1, 'x']\n")
    assert mixed["a"][0] == float("inf")
    assert mixed["a"][1] == 1
    assert mixed["a"][2] == "x"


def test_preserves_negative_zero_and_float_types_through_the_image_route():
    import math

    assert search("@", "[-0.0]")[0] == 0.0
    assert math.copysign(1.0, search("@", "[-0.0]")[0]) == -1.0
    assert type(search("@", "[1.0]")[0]) is float
    assert type(search("@", "[1]")[0]) is int


def test_handles_deeply_nested_results_without_python_recursion():
    depth = 200
    src = "[" * depth + "1" + "]" * depth
    value = search("@", src)
    for _ in range(depth):
        value = value[0]
    assert value == 1


def test_error_class_hierarchy():
    assert issubclass(JMESPathError, YeptrisError)
    for cls in (JMESPathSyntaxError, JMESPathUnknownFunctionError,
                JMESPathInvalidArityError, JMESPathInvalidTypeError,
                JMESPathInvalidValueError):
        assert issubclass(cls, JMESPathError)
    assert JMESPath.Error is JMESPathError
    assert JMESPath.SyntaxError is JMESPathSyntaxError
    assert JMESPath.UnknownFunctionError is JMESPathUnknownFunctionError
    assert JMESPath.InvalidArityError is JMESPathInvalidArityError
    assert JMESPath.InvalidTypeError is JMESPathInvalidTypeError
    assert JMESPath.InvalidValueError is JMESPathInvalidValueError


def test_raises_syntax_error_with_the_expression_column():
    with pytest.raises(JMESPathSyntaxError) as ei:
        search("", "{}")
    err = ei.value
    assert err.status == F.ERROR_JMESPATH_SYNTAX
    assert err.line == 1
    assert err.col == 1
    assert "syntax error" in str(err)

    with pytest.raises(JMESPathSyntaxError) as ei:
        search("foo.", "{}")
    err = ei.value
    assert err.line == 1
    assert err.col == 5
    assert "at line 1, column 5" in str(err)

    with pytest.raises(JMESPathSyntaxError):
        search("foo[", "{}")


def test_raises_unknown_function_error_outside_the_builtin_table():
    with pytest.raises(JMESPathUnknownFunctionError) as ei:
        search("unknown_function(`1`)", "{}")
    err = ei.value
    assert err.status == F.ERROR_JMESPATH_UNKNOWN_FUNCTION
    assert "unknown_function" in str(err)


def test_raises_invalid_arity_error_for_a_wrong_argument_count():
    with pytest.raises(JMESPathInvalidArityError) as ei:
        search("abs()", "{}")
    err = ei.value
    assert err.status == F.ERROR_JMESPATH_ARITY
    assert "invalid-arity" in str(err)
    with pytest.raises(JMESPathInvalidArityError):
        search("abs(`1`, `2`)", "{}")


def test_raises_invalid_type_error_for_a_function_argument_type_mismatch():
    with pytest.raises(JMESPathInvalidTypeError) as ei:
        search("abs(s)", JSON)
    err = ei.value
    assert err.status == F.ERROR_JMESPATH_TYPE
    assert err.line == 0
    assert "invalid-type" in str(err)
    with pytest.raises(JMESPathInvalidTypeError):
        search("length(n)", JSON)


def test_raises_invalid_value_error_for_a_zero_slice_step():
    with pytest.raises(JMESPathInvalidValueError) as ei:
        search("foo.bar[8:2:0]", JSON)
    err = ei.value
    assert err.status == F.ERROR_JMESPATH_VALUE
    assert "slice step cannot be zero" in str(err)


def test_raises_parse_error_when_text_is_neither_json_nor_yaml():
    with pytest.raises(ParseError) as ei:
        search("@", "a: [1\n")
    err = ei.value
    assert "line 2" in str(err)
    assert err.line == 2


def test_propagates_the_dump_route_refusal_for_an_unsupported_object():
    with pytest.raises(TypeError):
        search("@", object())


def test_frees_expressions_documents_and_results_on_every_path():
    for _ in range(100):
        assert search("list[*].a", JSON) == [1, 4, 10]
    for _ in range(50):
        with pytest.raises(JMESPathSyntaxError):
            search("foo.", "{}")
    for _ in range(50):
        with pytest.raises(JMESPathInvalidTypeError):
            search("abs(s)", JSON)
    assert search("n", JSON) == -3


def test_unavailable_face_raises_the_face_error(monkeypatch):
    monkeypatch.setattr(F, "JMESPATH_AVAILABLE", False)
    with pytest.raises(JMESPathError) as ei:
        search("n", JSON)
    assert "no JMESPath support" in str(ei.value)
    assert jp.available() is False


def _jmespath_header():
    roots = []
    env = os.environ.get("YEPTRIS_SRC")
    if env:
        roots.append(Path(env) / "src" / "include" / "yeptris")
    here = Path(__file__).resolve().parents[1]
    roots.append(here / "vendor" / "libyeptris" / "src" / "include" / "yeptris")
    roots.append(Path(__file__).resolve().parents[2] / "yeptris" / "src"
                 / "include" / "yeptris")
    for root in roots:
        cand = root / "jmespath.h"
        if cand.is_file():
            return cand
    return None


def test_jmes_value_layout_mirrors_the_engine_header():
    """YeptrisJmesValue's field order and platform layout are what the
    ctypes mirror (_JmesValue) reads; pinned against jmespath.h when the
    engine source is reachable (YEPTRIS_SRC, a vendored engine, or the
    sibling C checkout)."""
    header = _jmespath_header()
    if header is None:
        pytest.skip("engine jmespath.h not reachable (set YEPTRIS_SRC)")
    text = re.sub(r"/\*.*?\*/", "", header.read_text(encoding="utf-8"),
                  flags=re.S)
    m = re.search(r"typedef\s+struct\s+yeptris_jmes_value\s*\{(.*?)\}\s*"
                  r"YeptrisJmesValue\s*;", text, re.S)
    assert m, "jmespath.h: yeptris_jmes_value body not found"
    c_types = {
        "uint8_t": ctypes.c_uint8, "int64_t": ctypes.c_int64,
        "double": ctypes.c_double, "size_t": ctypes.c_size_t,
        "const char*": ctypes.c_void_p,
    }
    fields = []
    for decl in m.group(1).split(";"):
        decl = decl.strip()
        if not decl:
            continue
        typ, name = decl.rsplit(None, 1)
        assert typ in c_types, "jmespath.h: unmapped field type %r" % typ
        fields.append((name.strip(), c_types[typ]))
    assert fields, "jmespath.h: empty yeptris_jmes_value body"
    ref = type("Ref", (ctypes.Structure,), {"_fields_": fields})
    mirror = F._JmesValue
    assert ctypes.sizeof(ref) == ctypes.sizeof(mirror)
    assert [f[0] for f in fields] == [f[0] for f in mirror._fields_]
    for name, _ in fields:
        assert getattr(ref, name).offset == getattr(mirror, name).offset
