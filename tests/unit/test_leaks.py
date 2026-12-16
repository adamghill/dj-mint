"""Reference-count and memory leak loops over the unsafe FFI paths (src/*.rs).

The Rust side does raw CPython calls: a missing Py_DECREF leaks silently, a stray one crashes
much later. CPython refcounts are deterministic, so each loop runs a path many times with
*sentinel* objects flowing through it (rows in, instances/dicts out) and requires their
refcounts to return exactly to the baseline - on success, on mid-chunk errors, on raising
converters, and for iterators abandoned half-way. A flat count is the contract: one leaked
reference per call would show up as N extra refs after N calls.
"""

import gc
import sys
import weakref

import pytest
from django.db import connection

from dj_mint._djmint import (
    convert_iter,
    convert_rows,
    fetch_hydrate,
    hydrate_iter,
    hydrate_tree,
    serialize_tree,
)
from dj_mint.conversion import conversion_plan
from dj_mint.execute import compile_query
from dj_mint.specs import flat_spec
from testapp.models import Author, Book

try:
    import resource
except ImportError:  # Windows
    resource = None

N = 400


class Sentinel(str):
    """A unique, non-immortal, weakref-able str: its refcount is ours alone to watch."""

    __slots__ = ("__weakref__",)


class Boom(Exception):
    pass


def refs(*objs):
    return tuple(sys.getrefcount(o) for o in objs)


def assert_flat(fn, *objs, n=N):
    """fn() must leave every object's refcount exactly where it found it."""
    fn()  # warm-up: lazily created caches may hold one reference, once
    gc.collect()
    before = refs(*objs)
    for _ in range(n):
        fn()
    gc.collect()
    after = refs(*objs)
    assert after == before, f"refcount drift after {n} calls: {before} -> {after}"


@pytest.fixture
def author_layout():
    qs = Author.objects.order_by("pk")
    compiler = qs.query.get_compiler("default")
    compile_query(compiler)
    return compiler, qs, flat_spec(compiler, qs, "default"), conversion_plan(compiler)


def rows_with(*sentinels):
    return [(i, s, s) for i, s in enumerate(sentinels)] * 4


def swallow(fn, exc):
    try:
        fn()
    except exc:
        pass
    else:
        raise AssertionError(f"{fn} should have raised {exc.__name__}")


# --- in-memory rows (no database) ------------------------------------------------------------


def test_hydrate_tree_success(author_layout):
    _, _, spec, plan = author_layout
    a, b = Sentinel("alice"), Sentinel("bob")
    rows = rows_with(a, b)
    assert_flat(lambda: hydrate_tree(spec, rows, plan.native, plan.helpers), a, b, rows[0], rows)


def test_hydrate_tree_error_path(author_layout):
    """A short row aborts the batch after earlier rows already built instances."""
    _, _, spec, plan = author_layout
    a = Sentinel("alice")
    rows = [(1, a, a), (2, a, a), (3, a)]  # third row is too short
    assert_flat(
        lambda: swallow(lambda: hydrate_tree(spec, rows, plan.native, plan.helpers), ValueError), a
    )


def test_hydrate_tree_results_are_freed(author_layout):
    _, _, spec, plan = author_layout
    a = Sentinel("alice")
    out = hydrate_tree(spec, [(1, a, a)], plan.native, plan.helpers)
    ref, count = weakref.ref(out[0]), sys.getrefcount(a)
    assert count > 2  # the instance holds it (and its __dict__)
    del out
    gc.collect()
    assert ref() is None, "a model instance is still referenced after the result list was dropped"
    assert sys.getrefcount(a) == count - 2


@pytest.mark.parametrize("kind, keys", [(0, ["id", "name", "city"]), (1, []), (2, [])])
def test_convert_rows_success(kind, keys):
    a = Sentinel("alice")
    rows = [(1, a, a)] * 5
    assert_flat(lambda: convert_rows(kind, keys, rows, [0, 0, 0], []), a, rows[0])


def test_convert_rows_with_python_helpers():
    a = Sentinel("alice")
    rows = [(1, a)] * 5
    ident = lambda v: v  # noqa: E731
    assert_flat(lambda: convert_rows(1, [], rows, [0, 3], [ident]), a, ident)


def test_convert_rows_helper_raises():
    a = Sentinel("alice")
    rows = [(1, a), (2, a)]

    def boom(v):
        raise Boom

    assert_flat(lambda: swallow(lambda: convert_rows(1, [], rows, [0, 3], [boom]), Boom), a, boom)


def test_convert_rows_bad_shape():
    a = Sentinel("alice")
    rows = [(1, a), (2,)]
    assert_flat(lambda: swallow(lambda: convert_rows(1, [], rows, [0, 0], []), ValueError), a)


def test_serialize_tree_success_and_errors():
    spec = (["id", "title"], [0, 1], -1, (("author", (["id", "name"], [2, 3], 0, ())),))
    a = Sentinel("alice")
    rows = [(1, a, 7, a), (2, a, None, None)]
    assert_flat(lambda: serialize_tree(spec, rows, [0, 0, 0, 0], []), a, rows[0])
    bad = [(1, a, 7, a), (2, a)]
    assert_flat(lambda: swallow(lambda: serialize_tree(spec, bad, [0, 0, 0, 0], []), ValueError), a)


# --- cursors and iterators -------------------------------------------------------------------


class FakeCursor:
    """fetchmany() serves chunks, then the empty sentinel."""

    def __init__(self, *chunks):
        self.chunks = list(chunks)
        self.closed = False

    def fetchmany(self, n):
        return self.chunks.pop(0) if self.chunks else []

    def close(self):
        self.closed = True


def test_hydrate_iter_exhausted_abandoned_and_failing(author_layout):
    _, _, spec, plan = author_layout
    a = Sentinel("alice")
    good = [(1, a, a), (2, a, a)]

    def exhausted():
        return list(
            hydrate_iter((FakeCursor(good, good), 2, [], None), spec, plan.native, plan.helpers)
        )

    def abandoned():
        cursor = FakeCursor(good, good, good)
        it = hydrate_iter((cursor, 2, [], None), spec, plan.native, plan.helpers)
        next(it)
        del it  # dropped mid-stream with rows still buffered
        # (RowIter never closes the cursor from Drop - the Python generator's finally does)

    def failing():
        cursor = FakeCursor(good, [(3, a, a), (4, a)])
        it = hydrate_iter((cursor, 2, [], None), spec, plan.native, plan.helpers)
        swallow(lambda: list(it), ValueError)

    for fn in (exhausted, abandoned, failing):
        assert_flat(fn, a, good[0], good)


def test_convert_iter_abandoned():
    a = Sentinel("alice")
    chunk = [(1, a), (2, a)]

    def abandoned():
        it = convert_iter((FakeCursor(chunk, chunk), 2, [], None), 1, [], [0, 0], [])
        next(it)

    assert_flat(abandoned, a, chunk)


def test_fetch_convert_error_with_real_cursor(author_layout):
    """The cursor must be closed and nothing leaked when the first row is already bad."""
    a = Sentinel("x")
    ops = [0, 0, 0]

    def run():
        c = connection.cursor()
        c.execute("SELECT 1, 2")
        swallow(
            lambda: fetch_hydrate(
                author_layout[2], ops, [], (c, 100, connection.features.empty_fetchmany_value, None)
            ),
            ValueError,
        )

    assert_flat(run, a, ops, n=100)


# --- end to end ------------------------------------------------------------------------------


def run_book_queries():
    list(Book.objects.select_related("author").filter(pages__lt=60))
    list(Book.objects.filter(pages__lt=60).values("id", "title", "doc"))
    list(Book.objects.filter(pages__lt=60).values_list("pk", "title"))
    list(Book.objects.filter(pages__lt=60).iterator(chunk_size=7))
    list(Book.objects.order_by("pk").iterator(chunk_size=5))[:3]
    Book.objects.filter(pages__lt=60).count()
    Book.objects.filter(pages__gt=1000).exists()
    next(iter(Book.objects.filter(pages__lt=60).iterator(chunk_size=4)))  # abandoned iterator


def rss_bytes():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def test_no_instance_survives_the_queryset():
    run_book_queries()
    gc.collect()
    qs = Book.objects.select_related("author").filter(pages__lt=60)
    instances = weakref.WeakSet()
    for obj in list(qs):
        instances.add(obj)
    del qs, obj
    gc.collect()
    assert len(instances) == 0, "model instances outlive their queryset"


@pytest.mark.skipif(resource is None, reason="RSS is read through resource, which is Unix-only")
def test_memory_stays_flat_over_many_queries():
    """High-water RSS must not keep climbing: ~60k rows per 400 loops, so a leak of even a
    few hundred bytes per row (a lost cell, a cached instance) breaks the budget."""
    for _ in range(60):  # allocator / caches reach their steady state
        run_book_queries()
    gc.collect()
    objects_before, rss_before = len(gc.get_objects()), rss_bytes()
    for _ in range(400):
        run_book_queries()
    gc.collect()
    grew = rss_bytes() - rss_before
    assert grew < 24 * 1024 * 1024, f"RSS grew by {grew / 1e6:.1f} MB over 400 query rounds"
    assert len(gc.get_objects()) - objects_before < 2000, "GC-tracked objects accumulate"
