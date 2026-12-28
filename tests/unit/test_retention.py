"""Process-wide caches must not keep a request's *values* alive.

Cache entries are shared by every query of the same shape, so anything reachable from an entry
outlives the request that created it - user-supplied filter values (emails, ids, free text) would
sit in memory for the life of the process, and a huge `pk__in=[...]` list would be pinned too.
The probes below are weak-referenceable str subclasses: if any cache reaches one after the
queryset is gone, the weakref stays alive.
"""

import gc
import weakref

import pytest
from django.db.models import Count, F, Q, Value

from testapp.models import Author, Book


class Secret(str):
    """A str that can be weakly referenced (plain str can't)."""


def alive(ref):
    gc.collect()
    return ref() is not None


def run_and_forget(build):
    """Evaluate `build(secret)` (a queryset terminal), drop everything, return the weakref."""
    secret = Secret("s3cret-value")
    ref = weakref.ref(secret)
    build(secret)
    del secret
    return ref


CASES = {
    "filter-list": lambda s: list(Book.objects.filter(title=s)),
    "filter-count": lambda s: Book.objects.filter(title=s).count(),
    "filter-exists": lambda s: Book.objects.filter(title=s).exists(),
    "filter-in": lambda s: list(Book.objects.filter(title__in=[s, Secret("other")])),
    "filter-iterator": lambda s: list(Book.objects.filter(title=s).iterator()),
    "values": lambda s: list(Book.objects.filter(title=s).values("id", "title")),
    "values-list-flat": lambda s: list(Book.objects.filter(title=s).values_list("pk", flat=True)),
    "exclude": lambda s: list(Book.objects.exclude(title=s)),
    "joined": lambda s: list(Book.objects.filter(author__name=s)),
    "select-related": lambda s: list(Book.objects.select_related("author").filter(title=s)),
    "q-tree": lambda s: list(Book.objects.filter(Q(title=s) | Q(author__city=s))),
    "annotate-value": lambda s: list(Book.objects.annotate(tag=Value(s)).filter(pages__gt=0)[:3]),
    "annotate-agg": lambda s: list(
        Author.objects.annotate(n=Count("books", filter=Q(books__title=s))).filter(n__gte=0)
    ),
    "annotate-f": lambda s: list(Book.objects.annotate(x=F("pages") + 1).filter(title=s)),
    "annotated-count": lambda s: Book.objects.annotate(x=F("pages") + 1).filter(title=s).count(),
    "annotated-exists": lambda s: Author.objects.annotate(n=Count("books")).filter(name=s).exists(),
    "stock-path-extra": lambda s: list(Book.objects.extra(where=["title = %s"], params=[s])),
    "serialize": lambda s: list(__import__("dj_mint").serialize(Book.objects.filter(title=s))),
}


# Annotation memos are keyed by expression *content* (Value literals, aggregate filters), so these
# keep the literal until evicted. Bounded and tunable (cache.set_limits(memos=...)) but not
# value-free; strict xfail so fixing it later flips the test loudly.
# ("annotate-value" used to be here too: its probe has no exact key, and lazy.record._ANN_CHECK kept it
# under a key shared by every such expression. Those aren't memoized now.)
CONTENT_KEYED = {"annotate-agg"}


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            n, marks=pytest.mark.xfail(strict=True, reason="annotation memos are content-keyed")
        )
        if n in CONTENT_KEYED
        else n
        for n in CASES
    ],
)
@pytest.mark.parametrize("second_sight", [False, True], ids=["first-use", "second-sight"])
def test_caches_do_not_retain_filter_values(name, second_sight):
    # Second sight (production) fills from the second request and keeps the first one's key in
    # a seen-set: every request's value is checked either way.
    from dj_mint import lazy
    from dj_mint.cache import set_admission

    set_admission(second_sight=second_sight)
    lazy._forget_lazy_shapes()  # content-keyed memos from an earlier case would hide this one's
    build = CASES[name]
    # The *first* request of a shape is the one a cache entry is built from, so it is the one an
    # entry can pin; later hits are checked too (memos keyed by expression objects).
    first = run_and_forget(build)
    later = run_and_forget(build)
    again = run_and_forget(build)
    assert not alive(first), f"{name}: a cache entry still references the first request's value"
    assert not alive(later) and not alive(again), f"{name}: a memo retains a later request's value"


def test_memos_are_bounded_and_can_be_switched_off():
    from dj_mint import cache

    memos = [c for c in cache._live_caches() if c.kind == "memos"]
    assert memos
    old = {id(c): c.maxsize for c in memos}
    try:
        cache.set_limits(memos=5)
        for i in range(200):  # 200 distinct values through the params memo
            list(Book.objects.filter(pages=i))
        assert all(len(c) <= 5 for c in memos)
        cache.set_limits(memos=0)
        assert all(len(c) == 0 for c in memos)
        list(Book.objects.filter(pages=3))  # still correct with memoization off
        assert all(len(c) == 0 for c in memos)
    finally:
        for c in memos:
            c.maxsize = old[id(c)]


def test_shape_entries_hold_layouts_not_queries():
    """The compiler a shape entry keeps is detached: no where tree, no select params."""
    from dj_mint.cache import SHAPE_CACHE

    secret = Secret("layout-only")
    list(Book.objects.filter(title=secret).order_by("pk"))
    compilers = [
        e[0] if isinstance(e[0], object) and hasattr(e[0], "query") else e[3]
        for e in SHAPE_CACHE.values()
        if isinstance(e, tuple)
    ]
    assert compilers
    for compiler in (c for c in compilers if hasattr(c, "query")):
        assert not compiler.query.where.children
        assert all(not params for _e, (_sql, params), _a in compiler.select)


# --- no reference cycles ----------------------------------------------------------------------
#
# Django's own suite asserts that select_related() leaves no cyclic garbage (gc.DEBUG_SAVEALL +
# gc.garbage == []). A Query <-> compiler cycle (query._dj_mint_compile -> compiler.query) used to
# be hidden because the global cache pinned the pair forever; once entries stopped retaining the
# Query, the cycle surfaced as garbage for the cyclic GC to collect. Refcounting alone must free
# a query and everything it caches.

CYCLE_CASES = {
    "list": lambda: list(Book.objects.filter(pages__gt=1)),
    "select_related": lambda: list(Book.objects.select_related("author")),
    "values": lambda: list(Book.objects.filter(pages__gt=1).values("id", "title")),
    "iterator": lambda: list(Book.objects.filter(pages__gt=1).iterator(chunk_size=5)),
    "count": lambda: Book.objects.filter(pages__gt=1).count(),
    "exists": lambda: Book.objects.filter(pages__gt=1).exists(),
    "annotate": lambda: list(Book.objects.annotate(x=F("pages") + 1).filter(pages__gt=1)),
    "join": lambda: list(Book.objects.filter(author__name="alice")),
    "reused-queryset": lambda: [list(q) for q in [Book.objects.filter(pages__gt=1)] * 3],
}


@pytest.mark.parametrize("name", CYCLE_CASES)
def test_queries_leave_no_cyclic_garbage(name):
    from dj_mint.cache import SHAPE_CACHE

    build = CYCLE_CASES[name]
    for cold in (True, False):  # first use compiles + verifies; later uses hit the caches
        if cold:
            SHAPE_CACHE.clear()
        gc.collect()
        gc.set_debug(gc.DEBUG_SAVEALL)
        try:
            gc.collect()
            gc.garbage.clear()
            build()
            gc.collect()
            ours = [
                type(o).__name__
                for o in gc.garbage
                if type(o).__module__.startswith(("django.db", "dj_mint", "testapp"))
            ]
        finally:
            gc.set_debug(0)
            gc.garbage.clear()
        assert not ours, (
            f"{name} ({'cold' if cold else 'warm'}): cyclic garbage {sorted(set(ours))}"
        )
