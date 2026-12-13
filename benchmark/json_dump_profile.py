#!/usr/bin/env python3
"""json_dump_profile.py — the Python JSON DUMP referee (#234).

yeptris.json.dumps against json.dumps with the fair-benchmark rules
from the Ruby campaign (milestone 77): ORDER-ALTERNATING interleave
(a fixed order biases the second runner with cache warmth),
min/median/mean over head-to-head rounds. The metric is process CPU
time (the bindings audit's rule: a loaded box moves wall clock, not
the ratio). No GATE here: the ceiling is stated, not enforced -- this
face is ctypes-only, so its floor IS CPython's own encoder, and the
route's win is the engine round trip it no longer pays on a float-free
document.

Two corpora per size: float-free and float-bearing; each row names
the route that answered (the wire itself, or the engine round trip).

Usage: python benchmark/json_dump_profile.py [rounds=200]
"""

from __future__ import annotations

import gc
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import yeptris.json as yjson  # noqa: E402


def corpus(rows: int) -> dict:
    """Record-shaped, float-free (the serialbench fixtures' shape)."""
    items = []
    for i in range(rows):
        items.append({
            "id": i, "name": f"User {i}", "email": f"user{i}@example.com",
            "created_at": f"2023-01-{i % 28 + 1:02d}T10:00:00Z",
            "active": i % 2 == 0, "count": i * 3,
            "tags": [f"Item {i}-1", f"Item {i}-2"],
            "meta": {"origin": "generator", "version": "1.0", "path": f"/x/{i}"},
        })
    return {"items": items, "total": rows}


def with_floats(doc: dict) -> dict:
    doc = json.loads(json.dumps(doc))
    doc["items"] = [dict(item, score=item["id"] * 0.25) for item in doc["items"]]
    return doc


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    print(f"engine: {yjson.engine()}  rounds {rounds}")
    for label, rows in (("small", 1), ("medium", 1000), ("large", 10000)):
        base = corpus(rows)
        for kind, doc in (("float-free", base), ("float-bearing", with_floats(base))):
            text = json.dumps(doc, separators=(",", ":"))
            iters = max(1, min(300, 40_000 // max(1, len(text) // 200)))
            for _ in range(3):
                json.dumps(doc)
                yjson.dumps(doc)
            yep, std = [], []
            for r in range(rounds):
                if r % 2 == 0:
                    gc.collect()
                    t0 = time.process_time()
                    for _ in range(iters):
                        json.dumps(doc)
                    std.append((time.process_time() - t0) / iters)
                    gc.collect()
                    t0 = time.process_time()
                    for _ in range(iters):
                        yjson.dumps(doc)
                    yep.append((time.process_time() - t0) / iters)
                else:
                    gc.collect()
                    t0 = time.process_time()
                    for _ in range(iters):
                        yjson.dumps(doc)
                    yep.append((time.process_time() - t0) / iters)
                    gc.collect()
                    t0 = time.process_time()
                    for _ in range(iters):
                        json.dumps(doc)
                    std.append((time.process_time() - t0) / iters)

            def row(name, xs):
                return (f"{name:10s} min {min(xs)*1000:8.4f}  med "
                        f"{statistics.median(xs)*1000:8.4f}  mean "
                        f"{statistics.mean(xs)*1000:8.4f} ms")

            ratio = statistics.median(std) / statistics.median(yep)
            h2h = sum(1 for a, b in zip(yep, std) if a < b)
            # which route answered: the wire itself, or the engine round
            # trip (a float, or -- under the small-wire line -- a string
            # that merely looks numeric)
            route = ("wire" if yjson._wire_is_canonical(yjson._WIRE_COMPACT.encode(doc))
                     else "engine")
            print(f"{label:6s} {kind:13s} {len(text) // 1000:4d} KB  iters/chunk {iters}"
                  f"  route: {route}")
            print(row("yeptris", yep))
            print(row("json", std))
            print(f"median ratio (json / yeptris) {ratio:.3f}x  h2h {h2h}/{rounds}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
