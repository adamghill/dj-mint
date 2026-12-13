"""Deterministic work counters: how many Python/C calls a workload makes.

Wall-clock benchmarks wobble with the machine; a *count* does not. Python-level function calls
are what the fixed per-query cost of Django's ORM mostly is (build Query, clone, compile,
resolve expressions...), and a per-row Python call is exactly what the Rust hydration loop
exists to remove. Counting them gives exact, hardware-independent gates:

    py_calls(n) = a + b * n     b == 0  <=>  no Python runs per row

`sys.monitoring` (3.12+) delivers PY_START / PY_RESUME for Python frames and CALL for every call
made from Python bytecode (C functions included), at a cost that does not matter here.
"""

import gc
import sys
from contextlib import contextmanager

TOOL = sys.monitoring.OPTIMIZER_ID  # coverage/debuggers/profilers use other ids
EV = sys.monitoring.events


@contextmanager
def _no_gc():
    """A collection that lands inside a measurement runs other people's finalizers (Django 6.1's
    ModelState.__del__ is a Python frame per dead instance) and they get counted as fn()'s."""
    gc.collect()
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def count_calls(fn):
    """Run fn() once; return (python_frames_started, calls_made_from_bytecode)."""
    mon = sys.monitoring
    counts = [0, 0]

    def py_start(code, offset):
        counts[0] += 1

    def call(code, offset, callable_, arg0):
        counts[1] += 1

    mon.use_tool_id(TOOL, "dj-mint-calls")
    try:
        mon.register_callback(TOOL, EV.PY_START, py_start)
        mon.register_callback(TOOL, EV.PY_RESUME, py_start)
        mon.register_callback(TOOL, EV.CALL, call)
        # _no_gc() collects before the events go on: a collection while counting would run the
        # finalizers of an earlier workload's garbage (402 ModelState.__del__ frames after the
        # Prefetch form) and count them as fn()'s.
        with _no_gc():
            mon.set_events(TOOL, EV.PY_START | EV.PY_RESUME | EV.CALL)
            fn()
    finally:
        mon.set_events(TOOL, 0)
        for event in (EV.PY_START, EV.PY_RESUME, EV.CALL):
            mon.register_callback(TOOL, event, None)
        mon.free_tool_id(TOOL)
    return counts[0], counts[1]


def fit_calls(make, small=10, large=200):
    """(intercept, per_row) of python frames and of calls, from two row counts.

    The workload is warmed once first: caches (shape cache, plan caches, memos) are the *steady
    state* cost, which is what a long-running process pays."""
    results = []
    for n in (small, large):
        fn = make(n)
        fn()
        fn()
        results.append(count_calls(fn))
    (p1, c1), (p2, c2) = results
    span = large - small
    return {
        "py_a": p1 - (p2 - p1) / span * small,
        "py_b": (p2 - p1) / span,
        "c_a": c1 - (c2 - c1) / span * small,
        "c_b": (c2 - c1) / span,
    }


def top_frames(fn, k=8):
    """[(count, "file:line name"), ...] of the Python functions fn() entered most often - to see
    *which* function a per-row call count comes from."""
    from collections import Counter

    mon = sys.monitoring
    seen = Counter()

    def py_start(code, offset):
        seen[code] += 1

    mon.use_tool_id(TOOL, "dj-mint-calls")
    try:
        mon.register_callback(TOOL, EV.PY_START, py_start)
        mon.register_callback(TOOL, EV.PY_RESUME, py_start)
        mon.set_events(TOOL, EV.PY_START | EV.PY_RESUME)
        with _no_gc():
            fn()
    finally:
        mon.set_events(TOOL, 0)
        for event in (EV.PY_START, EV.PY_RESUME):
            mon.register_callback(TOOL, event, None)
        mon.free_tool_id(TOOL)
    return [(n, _describe(c)) for c, n in seen.most_common(k)]


def _describe(code):
    parts = code.co_filename.replace("\\", "/").split("/")
    return f"{'/'.join(parts[-2:])}:{code.co_firstlineno} {code.co_qualname}"


def frames_by_module(fn):
    """{"dj_mint/lazy.py": 41, "models/query.py": 12, ...}: where fn()'s Python frames live."""
    from collections import Counter

    mon = sys.monitoring
    seen = Counter()

    def py_start(code, offset):
        parts = code.co_filename.replace("\\", "/").split("/")
        seen["/".join(parts[-2:])] += 1

    mon.use_tool_id(TOOL, "dj-mint-calls")
    try:
        mon.register_callback(TOOL, EV.PY_START, py_start)
        mon.register_callback(TOOL, EV.PY_RESUME, py_start)
        mon.set_events(TOOL, EV.PY_START | EV.PY_RESUME)
        with _no_gc():
            fn()
    finally:
        mon.set_events(TOOL, 0)
        for event in (EV.PY_START, EV.PY_RESUME):
            mon.register_callback(TOOL, event, None)
        mon.free_tool_id(TOOL)
    return dict(seen.most_common())
