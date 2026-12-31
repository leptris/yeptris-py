"""The TOML 1.0.0 surface (toml.h, engine #1950; C 0.6.126+):
`TOML.load` / `loads` parse a TOML document into plain Python objects
over the engine's DOM. Skipped cleanly when the loaded engine lacks the
face (an engine older than 0.6.126, or a YEPTRIS_WITH_TOML-less build).
"""

import io

import pytest

from yeptris import YeptrisError
from yeptris import _ffi as F
from yeptris import toml as toml_mod
from yeptris.toml import TOML, TomlDecodeError, load, loads

pytestmark = pytest.mark.skipif(
    not toml_mod.available(),
    reason="the loaded libyeptris predates the TOML face (toml.h)")


def test_capability_probe():
    assert toml_mod.available() is True
    assert F.TOML_AVAILABLE is True
    assert TOML.available() is True


def test_loads_the_toml_value_kinds():
    src = (
        'title = "yeptris"\n'
        "count = 42\n"
        "ratio = 1.5\n"
        "enabled = true\n"
        "disabled = false\n"
        "literal = 'C:\\Users\\raw'\n"
        'escaped = "tab\\there \\"quoted\\""\n'
    )
    assert load(src) == {
        "title": "yeptris",
        "count": 42,
        "ratio": 1.5,
        "enabled": True,
        "disabled": False,
        "literal": "C:\\Users\\raw",
        "escaped": 'tab\there "quoted"',
    }
    # the Ruby-shaped door and the tomllib-shaped spelling answer the same
    assert TOML.load(src) == load(src)
    assert loads(src) == load(src)
    assert TOML.loads(src) == load(src)


def test_normalizes_integers_and_floats():
    src = (
        "hex = 0xDEADBEEF\n"
        "oct = 0o755\n"
        "bin = 0b1010\n"
        "underscores = 1_000_000\n"
        "neg = -17\n"
        "float = 6.626e-34\n"
        "inf = inf\n"
        "ninf = -inf\n"
        "nan = nan\n"
    )
    v = load(src)
    assert v["hex"] == 0xDEADBEEF
    assert v["oct"] == 0o755
    assert v["bin"] == 0b1010
    assert v["underscores"] == 1_000_000
    assert v["neg"] == -17
    assert v["float"] == 6.626e-34
    assert v["inf"] == float("inf")
    assert v["ninf"] == -float("inf")
    assert v["nan"] != v["nan"]  # NaN


def test_decodes_multiline_strings():
    src = 'a = """\nline1\nline2"""\nb = \'\'\'\nline1\nline2\'\'\'\n'
    assert load(src) == {"a": "line1\nline2", "b": "line1\nline2"}


def test_loads_tables_dotted_keys_arrays_inline_tables_arrays_of_tables():
    src = (
        "[server]\n"
        'host = "localhost"\n'
        "ports = [8080, 8443]\n"
        "[server.tls]\n"
        "enabled = true\n"
        'inline = { a = 1, b = "two" }\n'
        'dotted.key = "v"\n'
        "[[users]]\n"
        'name = "alice"\n'
        "[[users]]\n"
        'name = "bob"\n'
    )
    assert load(src) == {
        "server": {
            "host": "localhost",
            "ports": [8080, 8443],
            "tls": {
                "enabled": True,
                "inline": {"a": 1, "b": "two"},
                "dotted": {"key": "v"},
            },
        },
        "users": [{"name": "alice"}, {"name": "bob"}],
    }


def test_keeps_the_four_date_time_kinds_as_verbatim_strings():
    src = (
        "odt = 1979-05-27T07:32:00Z\n"
        "odt_offset = 1979-05-27 07:32:00-07:00\n"
        "ldt = 1979-05-27T07:32:00\n"
        "ld = 1979-05-27\n"
        "lt = 07:32:00\n"
        "arr = [1979-05-27, 07:32:00]\n"
    )
    v = load(src)
    assert v == {
        "odt": "1979-05-27T07:32:00Z",
        "odt_offset": "1979-05-27 07:32:00-07:00",
        "ldt": "1979-05-27T07:32:00",
        "ld": "1979-05-27",
        "lt": "07:32:00",
        "arr": ["1979-05-27", "07:32:00"],
    }
    for key in ("odt", "odt_offset", "ldt", "ld", "lt"):
        assert isinstance(v[key], str)


def test_keeps_a_quoted_merge_key_literal():
    assert load('"<<" = { x = 1 }\n') == {"<<": {"x": 1}}


def test_loads_an_empty_document_as_an_empty_dict():
    assert load("") == {}


def test_accepts_str_bytes_bytearray_and_file_like_sources():
    src = "a = 1\n"
    assert load(src) == {"a": 1}
    assert load(src.encode()) == {"a": 1}
    assert load(bytearray(src.encode())) == {"a": 1}
    assert load(io.StringIO(src)) == {"a": 1}
    assert load(io.BytesIO(src.encode())) == {"a": 1}
    with pytest.raises(TypeError):
        load(object())


def test_error_class_hierarchy():
    assert issubclass(TomlDecodeError, ValueError)
    assert issubclass(TomlDecodeError, YeptrisError)
    assert TOML.Error is TomlDecodeError


def test_error_carries_the_engine_line_col_and_status():
    with pytest.raises(TomlDecodeError) as ei:
        load("a = 1\nb = +01\n")
    err = ei.value
    assert err.status == F.ERROR_PARSE
    assert err.line == 2
    assert err.col == 5
    assert "invalid integer" in str(err)
    assert "at line 2, column 5" in str(err)


def test_reports_malformed_tables_and_keys_with_their_position():
    cases = {
        "a = [1, 2\n": ("unterminated array", 2, 1),
        "not toml": ("expected '=' after key", 1, 5),
        "[a]\n[a]\n": ("table already defined", 2, 4),
        "a = 1\na = 2\n": ("duplicate key", 2, 5),
        "a = 1979-02-29\n": ("invalid date day", 1, 5),
        "a.b = 1\n[a]\n": ("table already defined", 2, 4),
    }
    for src, (detail, line, col) in cases.items():
        with pytest.raises(TomlDecodeError) as ei:
            load(src)
        err = ei.value
        assert detail in str(err), src
        assert err.line == line, src
        assert err.col == col, src
        assert "at line %d, column %d" % (line, col) in str(err), src


def test_encoding_failure_carries_status_and_position():
    with pytest.raises(TomlDecodeError) as ei:
        load(b'a = "\xff"\n')
    err = ei.value
    assert err.status == F.ERROR_ENCODING
    assert err.line == 1
    assert err.col == 6
    assert "invalid UTF-8" in str(err)


def test_frees_the_document_on_success_and_error_paths():
    for _ in range(100):
        assert load('a = [1, { b = "x" }]\n') == {"a": [1, {"b": "x"}]}
    for _ in range(50):
        with pytest.raises(TomlDecodeError):
            load("a = [1\n")
    assert load("ok = true\n") == {"ok": True}


def test_unavailable_face_raises_the_face_error(monkeypatch):
    monkeypatch.setattr(F, "TOML_AVAILABLE", False)
    with pytest.raises(TomlDecodeError) as ei:
        load("a = 1\n")
    assert "no TOML support" in str(ei.value)
    assert toml_mod.available() is False
