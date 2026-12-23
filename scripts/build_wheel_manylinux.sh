#!/bin/bash
# The manylinux wheel legs' container payload (release.yml wheel-riscv64
# and wheel-manylinux; the release workflow cannot be dispatched on a
# branch without attaching wheels to a released tag, so this script is
# ALSO what the wheel-riscv64-validation.yml workflow runs against
# arbitrary refs).
#
# Runs INSIDE `docker run --platform linux/<arch>` on a manylinux image
# (emulated by QEMU on the x86_64 runner where the arch is foreign;
# i686 runs natively): builds the C engine at $C_TAG, grafts its source,
# builds the vendored abi3 wheel, auditwheel-repairs it, then runs the
# FULL pytest suite AND scripts/wheel_smoke.py against the INSTALLED
# wheel inside the same container (leptris/leptris-py#346's "full suite
# under qemu" guarantee — an emulated leg that only imports is not
# validated).
#
# The image decides the floor: manylinux2014_<arch> images yield
# manylinux2014_<arch>.manylinux_2_17_<arch>; the armv7l leg builds in
# manylinux_2_31_armv7l (pypa ships no manylinux2014_armv7l) and
# auditwheel picks the policy from the symbols the wheel references —
# a build that needs nothing past GLIBC_2.17 comes out
# manylinux2014_armv7l (the workflow asserts the tag); riscv64 has no
# manylinux2014 flavor and lands on manylinux_2_34/2_39.
#
# Layout expectations (the release workflow's staging):
#   /work/yeptris-py   — this repository's tree (staged, no .git)
#   /work/dist         — repaired wheels land here for the attach step
#   $C_TAG             — the lockstep C core tag (e.g. v0.6.63)
#   $PKG_TAG           — the package tag (grafted-source pin notes)
set -euo pipefail

WORK=/work
PKG="$WORK/yeptris-py"
C_SRC="$WORK/yeptris-c"
ARCH="$(uname -m)"

# Offline mode (the 32-bit manylinux2014_i686 container cannot resolve
# DNS on the runner): the workflow stages the C engine source at
# /work/yeptris-c and an i686 wheelhouse at /work/wheelhouse; when
# present, nothing below touches the network.
WHEELHOUSE="$WORK/wheelhouse"
PIP_OFFLINE=""
if [ -d "$WHEELHOUSE" ]; then
  PIP_OFFLINE="--no-index --find-links $WHEELHOUSE"
fi

echo "== $ARCH leg: manylinux $(cat /etc/os-release | grep -E '^PRETTY' ) =="
uname -m

# The manylinux images carry the interpreters under /opt/python/<tag>/
# bin — build with the abi3 FLOOR interpreter (cp39: the version the
# wheel's limited-api tag claims; free-threaded *t builds are not what
# the wheel targets). The riscv64 flavor keeps the full set.
PYBIN="$(ls -d /opt/python/cp39-cp39 2>/dev/null || true)"
if [ -z "$PYBIN" ]; then
  PYBIN="$(ls -d /opt/python/cp3*-cp3[0-9]* 2>/dev/null | grep -v 't$' | sort -V | tail -1 || true)"
fi
PYTHON="$(command -v python3 || true)"
if [ -n "$PYBIN" ] && [ -x "$PYBIN/bin/python3" ]; then
  PYTHON="$PYBIN/bin/python3"
fi
[ -n "$PYTHON" ] || { echo "no python interpreter found" >&2; exit 1; }
export PATH="$(dirname "$PYTHON"):$PATH"
echo "python: $($PYTHON -VV)"

# cmake >= 3.20: recent manylinux images ship it; the manylinux2014
# (CentOS 7) images do not have a new enough one — the pip cmake wheel
# covers every leg arch (manylinux2014 i686/ppc64le/s390x, 2_31 armv7l,
# 2_39 riscv64). No ninja here — the default Make generator builds the
# engine.
need_cmake=1
if command -v cmake >/dev/null; then
  vmajor="$(cmake --version | head -1 | sed -n 's/.* \([0-9]*\)\.\([0-9]*\).*/\1/p')"
  vminor="$(cmake --version | head -1 | sed -n 's/.* \([0-9]*\)\.\([0-9]*\).*/\2/p')"
  if [ "${vmajor:-0}" -gt 3 ] || { [ "${vmajor:-0}" -eq 3 ] && [ "${vminor:-0}" -ge 20 ]; }; then
    need_cmake=0
  fi
fi
if [ "$need_cmake" = 1 ]; then
  if command -v apt-get >/dev/null; then
    apt-get update -qq && apt-get install -y -qq --no-install-recommends cmake >/dev/null || \
      "$PYTHON" -m pip install -q $PIP_OFFLINE cmake
  else
    "$PYTHON" -m pip install -q $PIP_OFFLINE cmake
  fi
fi
cmake --version | head -1

# The C core, at the lockstep tag (the CI-on-released-tag law) — or
# the workflow's offline staging when the container has no DNS.
git config --global --add safe.directory "$WORK" || true
if [ ! -d "$C_SRC" ]; then
  git clone --quiet --depth 1 --branch "$C_TAG" https://github.com/leptris/yeptris "$C_SRC"
fi

cmake -B "$C_SRC/build" -S "$C_SRC" \
  -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
  -DYEPTRIS_BUILD_CLI=OFF -DYEPTRIS_BUILD_SHARED=ON
cmake --build "$C_SRC/build"

cd "$PKG"
bash scripts/graft_engine_source.sh "$C_SRC"

LIB="$C_SRC/build/src/libyeptris.so"
python3 -m pip install -q $PIP_OFFLINE setuptools wheel build auditwheel
if [ -n "$PIP_OFFLINE" ]; then
  # the offline wheelhouse carries patchelf for auditwheel too
  python3 -m pip install -q $PIP_OFFLINE patchelf
fi
YEPTRIS_VENDOR=1 YEPTRIS_LIB_PATH="$LIB" \
  YEPTRIS_SRC="$C_SRC/src" \
  python3 setup.py bdist_wheel --py-limited-api=cp39

mkdir -p "$WORK/dist/final"
# auditwheel repair picks the policy from the referenced symbols and
# proves the only external symbols sit inside it
auditwheel repair dist/*.whl -w "$WORK/dist/final"
ls -la "$WORK/dist/final"

# The full battery against the INSTALLED wheel: a clean venv with only
# the wheel + the test deps. The suite runs OUTSIDE the package tree —
# conftest.py's sys.path probe would otherwise shadow the wheel with
# the source tree (which has no _native extension of its own).
echo "== $(date -u +%H:%M:%S) venv =="
python3 -m venv "$WORK/venv"
# cp39's ensurepip bundles pip 23.0.1, whose vendored packaging predates
# armv7l/riscv64 manylinux support — upgrade pip FIRST or the repaired
# wheel is rejected as "not a supported wheel on this platform"
echo "== $(date -u +%H:%M:%S) pip upgrade =="
"$WORK/venv/bin/pip" install -q $PIP_OFFLINE --upgrade pip
echo "== $(date -u +%H:%M:%S) install wheel =="
"$WORK/venv/bin/pip" install -q --no-index "$WORK"/dist/final/*.whl
echo "== $(date -u +%H:%M:%S) install pytest pyyaml =="
"$WORK/venv/bin/pip" install -q $PIP_OFFLINE pytest pyyaml

mkdir -p "$WORK/suite"
cp -R "$PKG/tests" "$PKG/scripts" "$PKG/README.md" "$WORK/suite/"
cd "$WORK/suite"
echo "== $(date -u +%H:%M:%S) pytest (-u, verbose: progress visible while streaming) =="
if [ "$ARCH" = "s390x" ]; then
  cat > "$WORK/diag.py" <<'PY'
import ctypes, faulthandler
faulthandler.dump_traceback_later(15, exit=True)
import yeptris
from yeptris import _ffi as F
print("VER", getattr(yeptris, "__version__", "?"), "ENGINE", F._ENGINE_VERSION,
      "COLUMNS", F.COLUMNS, "RECORD_SIZE", F.RECORD_SIZE, flush=True)
def show(label, fn):
    try:
        print(label, repr(fn()), flush=True)
    except Exception as e:
        print(label, "EXC", type(e).__name__, str(e)[:300], flush=True)
show("load_b64_1", lambda: yeptris.load("k: !!binary YWJj"))
show("load_b64_2", lambda: yeptris.load("k: !!binary |\n  YWJq\n"))
show("dump_b", lambda: yeptris.dump({"b": b"\xb0\x98abc"}))
show("rt", lambda: yeptris.load(yeptris.dump({"b": b"\xb0\x98abc"})))
def dc():
    c = F._ValueColumns()
    payload = b"k: !!binary YWJj"
    st = F._lib.yeptris_value_drain_columns(payload, len(payload), 0, ctypes.byref(c))
    out = ("status", st, "count", c.count, "arena_len", c.arena_len)
    if st == 0 and c.count:
        n = c.count
        kinds = ctypes.string_at(c.kinds, n)
        tags = ctypes.string_at(c.tags, n)
        isk = ctypes.string_at(c.is_keys, n)
        bools = ctypes.string_at(c.bools, n)
        offs = (ctypes.c_uint32 * n).from_address(c.offs)
        lens = (ctypes.c_uint32 * n).from_address(c.lens)
        pays = (ctypes.c_int64 * n).from_address(c.payloads)
        arena = ctypes.string_at(c.arena, c.arena_len)
        out += ("kinds", list(kinds), "tags", list(tags), "is_keys", list(isk),
                "bools", list(bools), "offs", list(offs), "lens", list(lens),
                "pays", list(pays), "arena", arena)
        F._lib.yeptris_value_free_columns(ctypes.byref(c))
    return out
show("dc", dc)
print("record drain pieces:", flush=True)
rec = F._lib.yeptris_recorder_new_ex(0)
data = b'a: "x\\0y"\nb: tail\n'
print("data len", len(data), repr(data), flush=True)
st = F._lib.yeptris_recorder_feed(rec, data, len(data), 1)
print("feed st", st, flush=True)
n = ctypes.c_size_t(0)
raw = F._lib.yeptris_recorder_records(rec, ctypes.byref(n))
al = ctypes.c_size_t(0)
ap = F._lib.yeptris_recorder_arena(rec, ctypes.byref(al))
print("n", n.value, "alen", al.value, flush=True)
if n.value and n.value < 1000:
    body = ctypes.string_at(raw, n.value * F.RECORD_SIZE)
    print("records:", [tuple(r) for r in F._RECORD.iter_unpack(body)], flush=True)
print("arena:", ctypes.string_at(ap, al.value) if al.value < 1000 else ("HUGE", al.value), flush=True)
PY
  cat > "$WORK/diag_drain.py" <<'PY'
import faulthandler
faulthandler.dump_traceback_later(12, exit=True)
from yeptris._ffi import drain
print("drain start", flush=True)
r, a = drain(b'a: "x\\0y"\nb: tail\n', 0)
print("drain done", len(r), a, flush=True)
PY
  timeout 90 "$WORK/venv/bin/python" -u "$WORK/diag.py" || echo "diag rc=$?"
  timeout 20 "$WORK/venv/bin/python" -u "$WORK/diag_drain.py" || echo "drain rc=$?"
  "$WORK/venv/bin/python" -u -m pytest tests/test_binary.py -k "round_trip_all_shapes or load_both_spellings or pyyaml_cross_compatibility" -vv || echo "pytest rc=$?"
  exit 1
fi
"$WORK/venv/bin/python" -u -m pytest tests -v

# The release smoke battery, no env overrides (the vendored-lib proof)
cd "$WORK"
env -u YEPTRIS_LIB_PATH -u YEPTRIS_SRC \
  "$WORK/venv/bin/python" "$PKG/scripts/wheel_smoke.py"

echo "$ARCH LEG PASS"
