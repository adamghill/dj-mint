"""Concurrency: the shape cache, params memos and plan caches are process-wide and shared by
every thread (a WSGI/ASGI worker serves many requests at once, each on its own connection).

Expected results are computed *before* the threads start, under stock Django: `stock()` swaps
patched classes in place, so it must never run while other threads are querying.
"""

import random
import sys
import threading
from decimal import Decimal

import pytest
from django.db import connections
from django.db.models import F, Q

from dj_mint import cache
from dj_mint.cache import SHAPE_CACHE, ShapeCache
from helpers import stock
from testapp.models import Author, Book

THREADS = 8
ROUNDS = 8


def jobs():
    """(label, callable -> comparable) pairs: many values per shape, mixed equal-looking values,
    every terminal that has its own cached path."""
    out = []
    for v in (0, 1, 2, 3, 7, 40, 149, 1.0, True, "2", Decimal("3")):
        out.append((f"list pages={v!r}", lambda v=v: [b.pk for b in Book.objects.filter(pages=v)]))
        out.append((f"count pages__gt={v!r}", lambda v=v: Book.objects.filter(pages__gt=v).count()))
        out.append((f"exists pages={v!r}", lambda v=v: Book.objects.filter(pages=v).exists()))
    for t in (1, 1.0, "t1", "t1.0", "orphan"):
        out.append(
            (
                f"title={t!r}",
                lambda t=t: list(Book.objects.filter(title=t).values_list("pk", flat=True)),
            )
        )
    out += [
        (
            "select_related",
            lambda: [
                (b.pk, b.author and b.author.name)
                for b in Book.objects.select_related("author").filter(pages__lt=5)
            ],
        ),
        (
            "iterator",
            lambda: [b.pk for b in Book.objects.filter(pages__lt=30).iterator(chunk_size=7)],
        ),
        (
            "values",
            lambda: list(
                Book.objects.filter(pages__in=[1, 2, 3]).order_by("pk").values("id", "title")
            ),
        ),
        (
            "first",
            lambda: getattr(Book.objects.filter(pages__gt=10).order_by("pk").first(), "pk", None),
        ),
        (
            "q-tree",
            lambda: [
                b.pk for b in Book.objects.filter(Q(pages=1) | Q(title="orphan") | ~Q(flag=True))
            ],
        ),
        (
            "annotate",
            lambda: [
                (b.pk, b.double)
                for b in Book.objects.annotate(double=F("pages") * 2).filter(pages__lt=4)
            ],
        ),
        ("sliced", lambda: [b.pk for b in Book.objects.order_by("-pk")[2:5]]),
        (
            "author-join",
            lambda: [b.pk for b in Book.objects.filter(author__name="alice", pages__lt=3)],
        ),
        ("reverse", lambda: [a.pk for a in Author.objects.filter(books__pages=3)]),
    ]
    return out


@pytest.fixture
def tiny_caches():
    old = {id(c): c.maxsize for c in cache._live_caches()}
    yield
    for c in cache._live_caches():
        c.maxsize = old.get(id(c), c.maxsize)


def run_threads(work, n=THREADS):
    errors, barrier = [], threading.Barrier(n)

    def runner(i):
        try:
            barrier.wait()
            work(i)
        except BaseException as e:  # noqa: BLE001 - reported to the main thread
            errors.append(repr(e))
        finally:
            connections.close_all()

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible
    try:
        threads = [threading.Thread(target=runner, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
    finally:
        sys.setswitchinterval(old)
    assert not any(t.is_alive() for t in threads), "a worker thread hung"
    return errors


def check_concurrent(table):
    with stock():
        expected = {label: fn() for label, fn in table}
    SHAPE_CACHE.clear()  # cold: the threads race to compile and verify the same shapes
    mismatches = []

    def work(i):
        rnd = random.Random(i)
        for _ in range(ROUNDS):
            batch = list(table)
            rnd.shuffle(batch)
            for label, fn in batch:
                got = fn()
                if got != expected[label]:
                    mismatches.append((label, got, expected[label]))

    errors = run_threads(work)
    assert not errors, errors[:3]
    assert not mismatches, mismatches[:3]


def test_concurrent_queries_match_stock():
    check_concurrent(jobs())


def test_concurrent_queries_with_tiny_caches(tiny_caches):
    """Evictions race with lookups: every cache a few entries wide, far fewer than the shapes
    the jobs need, so entries are constantly evicted and recompiled under the other threads."""
    cache.set_limits(shapes=6, memos=6)
    check_concurrent(jobs())


def test_concurrent_queries_with_memoization_off(tiny_caches):
    cache.set_limits(memos=0)
    check_concurrent(jobs())


def test_shape_cache_put_survives_concurrent_writers():
    """put() evicts the oldest tenth while other threads insert/evict the same cache."""
    shared = ShapeCache(maxsize=50)
    bound = 50 + THREADS  # a racing writer may overshoot by at most one entry each

    def work(i):
        for n in range(1500):
            shared.put((i, n % 120), n)
            shared.put_if_absent((i, "x", n % 7), n)
            shared.get((i, n % 120))
            assert len(shared) <= bound

    assert not run_threads(work)
    assert len(shared) <= bound
