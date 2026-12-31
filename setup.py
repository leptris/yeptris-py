"""Optional native build (TODO.restructure/41/42): the fused JSON
materializer extension, linked against libyeptris.

Mirrors yeptris-ruby's extconf.rb conventions: YEPTRIS_LIB_PATH (the
shared library, file or its directory) + YEPTRIS_SRC (the C checkout)
drive includes/linkage; sibling-checkout fallbacks serve development.
Without them the package builds PURE — the no-C-extension contract is
the default install, the extension is the opt-in performance path
(feature-detected at import, ctypes fallback behind it).

WHEEL VENDORING (YEPTRIS_VENDOR=1, what the platform wheels set):
the extension is built against Py_LIMITED_API 0x03090000 (abi3 — one
wheel per platform serves CPython 3.9+, tagged via the bdist_wheel
py_limited_api option so pip/build frontends produce the abi3 tag) and
the shared libyeptris is COPIED into yeptris/_platform/<version>/ —
the location the ctypes ladder already searches — with a RELATIVE rpath
from the extension (@loader_path on macOS, $ORIGIN on Linux; never an
absolute build path, the platform-gem lesson). auditwheel repair on
Linux may relocate the lib into yeptris.libs/ — the wheel smoke gate
proves the final artifact loads either way.

FREE-THREADED BUILDS (PEP 703, yeptris-py#268): the stable ABI has no
free-threaded support, so when the building interpreter reports
Py_GIL_DISABLED the extension drops Py_LIMITED_API/py_limited_api and
compiles against the interpreter's full C API — bdist_wheel then tags
the wheel cp314t-cp314t-<platform> (a separate artifact, alongside the
cp39-abi3 wheel). The GIL builds keep abi3 unchanged.
"""

import os
import re
import shutil
import sys
import sysconfig
import tarfile
from pathlib import Path

from setuptools import Extension, setup

_PY39 = sys.version_info >= (3, 9)


def _free_threaded() -> bool:
    """True when building for a free-threaded interpreter (cpXYt):
    PEP 703's build defines Py_GIL_DISABLED in sysconfig and does not
    support the stable ABI (abi3 wheels are GIL-build only)."""
    return bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def _src_roots():
    env = os.environ.get("YEPTRIS_SRC")
    if env:
        yield Path(env)
    here = Path(__file__).resolve().parent
    yield here / "vendor" / "libyeptris" / "src"
    yield here.parent / "yeptris" / "src"


def _lib_dirs():
    env = os.environ.get("YEPTRIS_LIB_PATH")
    if env:
        p = Path(env)
        yield p if p.is_dir() else p.parent
    here = Path(__file__).resolve().parent
    # the wheel recipe (scripts/ci_engine_build.sh) and the sdist build
    # (_build_vendored) stage the engine under vendor/libyeptris
    vendored = here / "vendor" / "libyeptris"
    yield vendored / "build-uni"
    yield vendored / "build" / "src"
    yield vendored / "build" / "bin" / "Release"
    for build in ("build-shared", "build", "build-validate"):
        yield here.parent / "yeptris" / build / "src"


def _lib_file():
    # the MSVC build names the DLL yeptris.dll (and stages under
    # bin/Release); both spellings are probed wherever they may sit
    names = ("libyeptris.dylib", "libyeptris.so", "yeptris.dll", "libyeptris.dll")
    return next((d / n for d in _lib_dirs() for n in names if (d / n).exists()), None)


def _implib_dirs(lib_file: Path):
    # MSVC links the ext against the IMPORT library (yeptris.lib), not
    # the DLL — CMake's VS generator stages it away from the DLL
    # (build/src/Release while the DLL is in build/bin/Release), so
    # search the CMake build dir rather than guessing the offset
    dirs = [lib_file.parent]
    roots = [p for p in lib_file.parents if p.name == "build"]
    roots.append(Path(__file__).resolve().parent / "vendor" / "libyeptris" / "build")
    for root in roots:
        if not root.is_dir():
            continue
        for cand in sorted(root.rglob("yeptris.lib")):
            if cand.parent not in dirs:
                dirs.append(cand.parent)
    return dirs


def _c_version(src_root: Path) -> str:
    text = (src_root.parent / "CMakeLists.txt").read_text()
    for line in text.splitlines():
        if "VERSION " in line and line.strip().lstrip().startswith("VERSION"):
            return line.split("VERSION")[1].strip()
    raise RuntimeError("CMakeLists VERSION not found")


def _build_vendored():
    # libyeptris rides EVERY artifact: when no prebuilt lib matches
    # (pip fell back to the sdist on an uncovered platform), build
    # the vendored C sources into the package's _platform tree.
    # YEPTRIS_PURE=1 keeps the pure py3-none-any wheel pure (the
    # fallback artifact; the sdist still carries the sources)
    if os.environ.get("YEPTRIS_PURE", "") == "1":
        return None
    here = Path(__file__).resolve().parent
    vendored = next(
        (p for p in (here / "vendor" / "libyeptris", here.parent / "yeptris") if (p / "CMakeLists.txt").is_file()),
        None,
    )
    if vendored is None or shutil.which("cmake") is None:
        return None
    import subprocess

    m = re.search(r"^\s*VERSION\s+([0-9.]+)", (vendored / "CMakeLists.txt").read_text(), re.M)
    if m is None:
        return None
    ver = m.group(1)
    out_dir = here / "yeptris" / "_platform" / f"v{ver}"
    # the build dir sits beside the source so the metadata pass and the
    # wheel build (pip runs setup.py more than once) share one build
    build = vendored / "build"
    args = [
        "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_TESTING=OFF",
        "-DYEPTRIS_BUILD_CLI=OFF",
        "-DYEPTRIS_BUILD_BENCHMARKS=OFF",
        "-DYEPTRIS_BUILD_SHARED=ON",
    ]
    if not (build / "CMakeCache.txt").is_file():
        if subprocess.run(["cmake", "-S", str(vendored), "-B", str(build), *args]).returncode != 0:
            return None
    if subprocess.run(["cmake", "--build", str(build), "--config", "Release"]).returncode != 0:
        return None
    libs = [
        p.resolve()
        for p in list(build.glob("**/libyeptris.so*")) + list(build.glob("**/libyeptris*.dylib"))
        if p.is_file()
    ]
    if not libs:
        return None
    # vendor the SONAME file (libyeptris.so.0 / libyeptris.0.dylib) plus
    # the plain link name the extension's -lyeptris resolves
    real = next((p for p in libs if p.name not in ("libyeptris.so", "libyeptris.dylib")), libs[0])
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / real.name
    shutil.copy2(real, dest)
    alias = out_dir / ("libyeptris.dylib" if sys.platform == "darwin" else "libyeptris.so")
    if alias.name != real.name:
        shutil.copy2(real, alias)
    return dest


def _native_ext(vendor: bool):
    src_root = next((r for r in _src_roots() if (r / "include").is_dir()), None)
    lib_file = _lib_file()
    if lib_file is None:
        lib_file = _build_vendored()
    if src_root is None or lib_file is None:
        return None

    include_dirs = [str(src_root / "include"), str(src_root / "yeptris")]
    for gen in ("build-shared/generated", "build/generated"):
        g = src_root.parent / gen
        if g.is_dir():
            include_dirs.append(str(g))

    here = Path(__file__).resolve().parent
    platform_root = (here / "yeptris" / "_platform").resolve()
    vendored_root = (here / "vendor" / "libyeptris").resolve()
    # a lib inside the package's _platform tree (the sdist install's
    # _build_vendored) or under vendor/libyeptris (the wheel recipe's
    # build) is vendored into _platform/<v>/ and reached relatively, so
    # the installed tree is relocatable
    dest_root = lib_file.resolve()
    relocate = vendor or platform_root in dest_root.parents or vendored_root in dest_root.parents

    if relocate:
        c_ver = _c_version(src_root)
        vdir = here / "yeptris" / "_platform" / f"v{c_ver}"
        vdir.mkdir(parents=True, exist_ok=True)
        real = lib_file.resolve()
        # vendor under the REAL soname name (DT_NEEDED is the soname,
        # and auditwheel checks the wheel tree for it) and under the
        # plain link name; Windows also under libyeptris.dll for the
        # ctypes ladder's glob
        aliases = {real.name, lib_file.name}
        if real.name == "yeptris.dll":
            aliases.add("libyeptris.dll")
        else:
            aliases.add("libyeptris.dylib" if sys.platform == "darwin" else "libyeptris.so")
        for name in sorted(aliases):
            dest = vdir / name
            if dest.exists() and dest.resolve() == real:
                continue
            shutil.copy2(real, dest)
        if vendor:
            # the distribution contract: compiled packages carry the C
            # sources too (a single tarball — package_data's
            # _platform/*/* glob is two levels deep) for anyone
            # rebuilding against their own toolchain
            c_root = src_root.parent
            srcball = vdir / "libyeptris-src.tar.gz"
            with tarfile.open(srcball, "w:gz") as tf:
                for name in ("CMakeLists.txt", "cmake", "src"):
                    tf.add(c_root / name, arcname=f"libyeptris/{name}")
        # the interpreter-independence law (the platform-gem lesson):
        # no absolute rpath, no host-python link — the lib sits inside
        # the package and the extension reaches it relatively
        rel = f"_platform/v{c_ver}"
        if sys.platform == "darwin":
            link = {"extra_link_args": [f"-Wl,-rpath,@loader_path/{rel}"]}
        elif sys.platform == "win32":
            # distutils: "don't know how to set runtime library search
            # path for MSVC" — the loader finds the DLL on PATH
            link = {}
        else:
            link = {"runtime_library_dirs": [f"$ORIGIN/{rel}"]}
        lib_dir, lib_name = str(vdir), "yeptris"
    else:
        lib_dir = str(lib_file.parent)
        if sys.platform == "darwin":
            link = {"extra_link_args": [f"-Wl,-rpath,{lib_dir}"]}
        elif sys.platform == "win32":
            link = {}
        else:
            link = {"runtime_library_dirs": [lib_dir]}
        lib_name = "yeptris"

    # win32 links the IMPORT library (found beside the C build tree);
    # POSIX links the SONAME directly out of the vendored/lib dir
    if sys.platform == "win32":
        link_dirs = [str(d) for d in _implib_dirs(lib_file)]
    else:
        link_dirs = [lib_dir]

    free_threaded = _free_threaded()
    ext_kwargs = {}
    if not free_threaded:
        # abi3 (stable ABI 3.9+): the GIL-build wheel
        ext_kwargs["define_macros"] = [("Py_LIMITED_API", "0x03090000")]
        ext_kwargs["py_limited_api"] = True
    return Extension(
        "yeptris._native",
        ["ext/yeptris_native.c"],
        include_dirs=include_dirs,
        library_dirs=link_dirs,
        libraries=[lib_name],
        extra_compile_args=["-O3"],
        **ext_kwargs,
        **link,
    )


_vendor = os.environ.get("YEPTRIS_VENDOR", "") == "1"
ext = _native_ext(_vendor)
if os.environ.get("YEPTRIS_NATIVE_BUILD", "") == "1" and ext is None:
    sys.exit("YEPTRIS_NATIVE_BUILD=1 but libyeptris was not found "
             "(set YEPTRIS_LIB_PATH and YEPTRIS_SRC)")

_packages = ["yeptris", "yeptris.yaml"]
_platform_root = Path(__file__).resolve().parent / "yeptris" / "_platform"
if _platform_root.is_dir():
    _packages.append("yeptris._platform")
    _packages.extend(f"yeptris._platform.{p.name}" for p in _platform_root.iterdir() if p.is_dir())


def _limited_api() -> str:
    # the abi3 wheel tag is the SSOT floor (pyproject requires-python,
    # == leptris-runtime.toml [python].floor): cp39-abi3-<platform>.
    # Set as a bdist_wheel option so pip/build frontends (cibuildwheel)
    # tag the wheel abi3, not only `setup.py bdist_wheel --py-limited-api`
    try:
        text = (Path(__file__).resolve().parent / "pyproject.toml").read_text()
        m = re.search(r'^requires-python\s*=\s*">=(\d+)\.(\d+)"', text, re.M)
        if m:
            return f"cp{m.group(1)}{m.group(2)}"
    except OSError:
        pass
    return "cp39"


setup(
    packages=_packages,
    ext_modules=[ext] if ext is not None else [],
    # the vendored C library rides the wheel on platforms auditwheel
    # does not repair (Windows: nothing else pulls the DLL in — the
    # ctypes ladder globs these paths)
    package_data={"yeptris._platform": ["*/*", "*"]},
    # free-threaded builds are versioned (cp314t-cp314t): no abi3 option
    options={} if _free_threaded() else {"bdist_wheel": {"py_limited_api": _limited_api()}},
)
