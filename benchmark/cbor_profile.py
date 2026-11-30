#!/usr/bin/env python3
"""cbor_profile.py — the Python CBOR referee (yeptris#1770).

The json_profile.py fair-benchmark rules, on the CBOR face: ORDER-
ALTERNATING interleave (a fixed order biases the second runner with
cache warmth), min/median/mean over head-to-head rounds, and GATE
semantics — GATE_PARSE=1.5 / GATE_DUMP=3.0 exit 1 when the mean ratio
meets the threshold (a loss fails CI).

The corpus is the serialbench medium recipe (1000 user records —
{"users": [{id, name, email, created_at, profile{age, city,
preferences{theme, notifications}}}]}), CBOR-encoded by cbor2 when it
is installed (the competitor column rides cbor2.loads/dumps as
serialbench prices them) and by this package otherwise.

Usage: python benchmark/cbor_profile.py [rounds=120]
Env:  SERIALBENCH_FIXTURES — use <dir>/medium.cbor as the corpus
"""

from __future__ import annotations

import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import yeptris.cbor as ycbor  # noqa: E402


def corpus() -> bytes:
    env = os.environ.get("SERIALBENCH_FIXTURES")
    if env:
        return open(os.path.join(env, "medium.cbor"), "rb").read()
    record = {
        "id": 0, "name": "User 0", "email": "user0@example.com",
        "created_at": "2023-01-01T10:00:00Z",
        "profile": {"age": 20, "city": "City 0",
                    "preferences": {"theme": "light", "notifications": False}},
    }
    users = []
    for i in range(1000):
        r = dict(record)
        r["id"] = i
        r["name"] = f"User {i}"
        r["email"] = f"user{i}@example.com"
        r["created_at"] = f"2023-01-{(i % 28) + 1:02d}T10:00:00Z"
        r["profile"] = dict(r["profile"])
        r["profile"]["age"] = 20 + (i % 50)
        r["profile"]["city"] = f"City {i % 97}"
        users.append(r)
    try:
        import cbor2

        return cbor2.dumps({"users": users}, canonical=True)
    except ImportError:
        return ycbor.dump({"users": users})


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    data = corpus()
    value = ycbor.load(data)
    assert len(data) > 100_000

    try:
        import cbor2

        def c2parse():
            return cbor2.loads(data)

        def c2generate():
            return cbor2.dumps(cbor2.loads(data), canonical=True)

        have_cbor2 = True
    except ImportError:
        have_cbor2 = False

    warm = 5
    for _ in range(warm):
        ycbor.load(data)
        ycbor.dump(ycbor.load(data))
        if have_cbor2:
            c2parse()
            c2generate()

    yparse, ygen, cparse, cgen, ydump = [], [], [], [], []
    for r in range(rounds):
        # alternate who runs first: a fixed order biases the second
        # runner with cache warmth (the milestone-77 lesson)
        first = r % 2 == 0
        def _t(fn, sink):
            t0 = time.perf_counter()
            fn()
            sink.append(time.perf_counter() - t0)

        if first:
            _t(lambda: ycbor.load(data), yparse)
            if have_cbor2:
                _t(c2parse, cparse)
            _t(lambda: ycbor.dump(value), ydump)
            if have_cbor2:
                _t(c2generate, cgen)
            _t(lambda: ycbor.dump(ycbor.load(data)), ygen)
        else:
            _t(lambda: ycbor.dump(ycbor.load(data)), ygen)
            if have_cbor2:
                _t(c2generate, cgen)
            _t(lambda: ycbor.dump(value), ydump)
            if have_cbor2:
                _t(c2parse, cparse)
            _t(lambda: ycbor.load(data), yparse)

    def row(name, xs):
        if not xs:
            return f"{name:16s} (cbor2 not installed)"
        return (f"{name:16s} min {min(xs)*1000:7.3f}  med "
                f"{statistics.median(xs)*1000:7.3f}  mean "
                f"{statistics.mean(xs)*1000:7.3f} ms")

    print(f"corpus {len(data)//1024} KB  rounds {rounds}")
    print(row("yeptris parse", yparse))
    print(row("yeptris dump", ydump))
    print(row("yeptris gen-op", ygen))
    if have_cbor2:
        print(row("cbor2 parse", cparse))
        print(row("cbor2 gen-op", cgen))
        pr = statistics.mean(yparse) / statistics.mean(cparse)
        gr = statistics.mean(ygen) / statistics.mean(cgen)
        print(f"mean ratios  parse {pr:.2f}x   generation {gr:.2f}x  (cbor2 = 1x)")
        ph2h = sum(1 for a, b in zip(yparse, cparse) if a < b)
        print(f"h2h parse {ph2h}/{rounds}")

    for env_key, xs, ref in (("GATE_PARSE", yparse, cparse),
                             ("GATE_DUMP", ygen, cgen)):
        gate = os.environ.get(env_key, "")
        if gate and have_cbor2:
            threshold = float(gate)
            ratio = statistics.mean(xs) / max(statistics.mean(ref), 1e-12)
            if ratio >= threshold:
                print(f"{env_key} FAILED: mean ratio {ratio:.3f}x >= {threshold}")
                return 1
            print(f"{env_key} PASSED: mean ratio {ratio:.3f}x < {threshold}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
