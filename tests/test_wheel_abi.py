"""Wheel allele selection (#269, leptris/.github#48).

The runtime SSOT declares versioned_minors; the shared wheel release
workflow builds one <platform>-versioned cell per platform for them,
exporting LEPTRIS_WHEEL_ABI=versioned into that cell's CIBW_ENVIRONMENT
(abi3 for the baseline cells). setup.py's build plan must then emit the
versioned-only allele (yeptris._native_fast, no py_limited_api tag) for
those cells and the abi3 baseline for the rest.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import sysconfig

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent

_STRIP = (
    "YEPTRIS_ABI3",
    "YEPTRIS_VERSIONED",
    "YEPTRIS_VENDOR",
    "YEPTRIS_LIB_PATH",
    "YEPTRIS_SRC",
    "YEPTRIS_PURE",
    "LEPTRIS_WHEEL_ABI",
)


def test_ssot_declares_versioned_minors_beside_abi3():
    text = (ROOT / "leptris-runtime.toml").read_text()
    assert re.search(r'^abi\s*=\s*"abi3"', text, re.M)
    m = re.search(r"^versioned_minors\s*=\s*\[([^\]]*)\]", text, re.M)
    assert m, "leptris-runtime.toml must declare versioned_minors"
    assert re.findall(r'"([^"]+)"', m.group(1)) == ["3.12", "3.13", "3.14"]


@pytest.mark.skipif(
    bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
    reason="free-threaded builds are always versioned-only",
)
@pytest.mark.parametrize(
    "env_extra,allele,limited",
    [
        ({"LEPTRIS_WHEEL_ABI": "versioned"}, "yeptris._native_fast", False),
        ({"LEPTRIS_WHEEL_ABI": "abi3"}, "yeptris._native", True),
        ({}, "yeptris._native", True),  # dev default: abi3 + versioned
        ({"LEPTRIS_WHEEL_ABI": "abi3", "YEPTRIS_VERSIONED": "1"}, "yeptris._native_fast", False),
    ],
)
def test_build_plan_alleles(tmp_path, env_extra, allele, limited):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    for name in ("setup.py", "pyproject.toml", "leptris-runtime.toml"):
        shutil.copy2(ROOT / name, pkg / name)
    eng = tmp_path / "eng"
    (eng / "src" / "include").mkdir(parents=True)
    (eng / "lib").mkdir()
    libname = (
        "libyeptris.dylib"
        if sys.platform == "darwin"
        else ("yeptris.dll" if sys.platform == "win32" else "libyeptris.so")
    )
    lib = eng / "lib" / libname
    lib.write_bytes(b"")
    env = {k: v for k, v in os.environ.items() if k not in _STRIP}
    env.update(
        YEPTRIS_SRC=str(eng / "src"),
        YEPTRIS_LIB_PATH=str(lib),
        **env_extra,
    )
    # a stub setuptools module records what setup() would build; the real
    # package is never required (or imported) by this test
    code = (
        "import json, runpy, sys, types\n"
        "cap = {}\n"
        "mod = types.ModuleType('setuptools')\n"
        "class Ext:\n"
        "    def __init__(self, name, sources, **kw):\n"
        "        self.name, self.sources, self.kw = name, sources, kw\n"
        "mod.Extension = Ext\n"
        "mod.setup = lambda **kw: cap.update(kw)\n"
        "sys.modules['setuptools'] = mod\n"
        "runpy.run_path('setup.py', run_name='__main__')\n"
        "print(json.dumps({'options': cap.get('options') or {},"
        " 'exts': [e.name for e in (cap.get('ext_modules') or [])]}))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=pkg,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    rec = json.loads(out.stdout.strip().splitlines()[-1])
    assert allele in rec["exts"], rec
    if limited:
        assert rec["options"].get("bdist_wheel", {}).get("py_limited_api") == "cp39"
    else:
        assert "yeptris._native" not in rec["exts"], rec
        assert "py_limited_api" not in rec["options"].get("bdist_wheel", {})
    if not env_extra:
        # the dev default under the abi3 policy builds both alleles
        assert "yeptris._native_fast" in rec["exts"], rec
