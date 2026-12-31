"""yeptris — YAML for Python at libleptris speed.

An FFI-based (no C extension) YAML library over libyeptris. The
neutral surface lives here; `yeptris.yaml` carries the PyYAML-
compatible one.
"""

from ._errors import (  # noqa: F401 — the taxonomy, at package level too
    ComposerError,
    ConstructorError,
    EmitterError,
    MarkedYAMLError,
    ParserError,
    ReaderError,
    RepresenterError,
    ScannerError,
    ValidationError,
    YAMLError,
    ParseError,
    YeptrisError,
)
from . import _ffi
from ._dumper import dump, dump_all
from ._loader import load, load_all
from ._loader import load_all_async, safe_load_all_async
from ._validate import Schema  # noqa: F401 — the compiled JSON-Schema
# economy's class, at package level (#209); the full face (compile_schema,
# validate, Diagnostic, ...) rides the `yeptris.schema` submodule


def engine_version() -> str:
    """The version string reported by the loaded libyeptris engine."""
    return _ffi.engine_version()


try:  # pyproject.toml is the version SSOT; the dev tree (not
    # installed) falls back to reading it directly
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("yeptris")
    except PackageNotFoundError:
        import re

        __version__ = re.search(
            r'^version = "(.+)"',
            __import__("pathlib").Path(__file__).resolve().parent.parent.joinpath(
                "pyproject.toml").read_text(),
            re.M,
        ).group(1)
except Exception:  # pragma: no cover - metadata always present when installed
    __version__ = "0.0.0"

__all__ = [
    "load", "load_all", "load_all_async", "safe_load_all_async",
    "dump", "dump_all",
    "Schema",
    "YeptrisError", "ParseError",
    "YAMLError", "MarkedYAMLError", "ValidationError",
    "ReaderError", "ScannerError", "ParserError", "ComposerError",
    "ConstructorError", "RepresenterError", "EmitterError",
    "engine_version",
    "__version__",
]
