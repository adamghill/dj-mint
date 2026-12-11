"""shaped_compile(): compiled SQL reused across different queryset objects of
the same shape - the common per-request pattern where each call builds a
fresh Query. Param re-derivation is verified against Django's own params on
first compile (same_values), else the shape is marked LEFT_TO_DJANGO.
"""

import threading

import pytest
from django.db import connection, connections
from django.db.models import Count, Q
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import CaptureQueriesContext

from dj_mint.compiler import _LEFT_TO_DJANGO, _SHAPE_CACHE, cached_compile, shaped_compile
from helpers import stock
from testapp.models import Author, Book


@pytest.fixture(autouse=True)
def clean_cache():
    _SHAPE_CACHE.clear()
    yield
    _SHAPE_CACHE.clear()


def counting_as_sql(monkeypatch):
    calls = []
    as_sql = SQLCompiler.as_sql

    def counting(self, *args, **kwargs):
        calls.append(self)
        return as_sql(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "as_sql", counting)
    return calls


def captured(make):
    with CaptureQueriesContext(connection) as ctx:
        out = make()
    return out, [q["sql"] for q in ctx.captured_queries]


def test_same_shape_different_querysets_share_compile(monkeypatch):
    """filter(pages=N) with different N hits one cache entry, correct rows."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(pages=3).order_by("pk")]
        expected7 = [b.pk for b in Book.objects.filter(pages=7).order_by("pk")]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pages=3).order_by("pk")] == expected
    assert len(calls) == 1  # miss: compiled + verified + cached
    assert [b.pk for b in Book.objects.filter(pages=7).order_by("pk")] == expected7
    assert len(calls) == 1  # hit: no as_sql at all


def test_params_vary_but_sql_is_shared(monkeypatch):
    """Different values share the compiled statement: one as_sql, correct
    rows per value. (Captured query logs interpolate params for display,
    so the call count - not the displayed SQL - is the signal.)"""
    with stock():
        exp3 = [b.pk for b in Book.objects.filter(pages=3).order_by("pk")[:5]]
        exp9 = [b.pk for b in Book.objects.filter(pages=9).order_by("pk")[:5]]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pages=3).order_by("pk")[:5]] == exp3
    assert [b.pk for b in Book.objects.filter(pages=9).order_by("pk")[:5]] == exp9
    assert len(calls) == 1  # compiled once, reused on the second call


def test_distinct_shapes_dont_collide(monkeypatch):
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages=3)[:5])
    list(Book.objects.filter(pages=3)[:10])  # different LIMIT: different shape
    list(Book.objects.filter(title="t1")[:5])  # different field: different shape
    list(Book.objects.filter(pages__gt=3)[:5])  # different lookup: different shape
    list(Book.objects.filter(pages__in=[1, 2])[:5])  # different arity: different shape
    list(Book.objects.filter(pages__in=[1, 2, 3])[:5])
    assert len(calls) == 6


def test_in_lookup_param_counts(monkeypatch):
    """`in` params are re-derived per call, deduplicated like Django's."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(pk__in=[1, 2, 3])]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pk__in=[1, 2, 3])] == expected
    assert [b.pk for b in Book.objects.filter(pk__in=[3, 1, 3, 1, 2, 2])] == expected
    assert len(calls) == 1  # deduped arity (3) matches: hit


def test_isnull_true_and_false(monkeypatch):
    with stock():
        yes = [b.pk for b in Book.objects.filter(flag__isnull=True)]
        no = [b.pk for b in Book.objects.filter(flag__isnull=False)]
    assert [b.pk for b in Book.objects.filter(flag__isnull=True)] == yes
    assert [b.pk for b in Book.objects.filter(flag__isnull=False)] == no


def test_empty_in_is_cached_as_empty(monkeypatch):
    calls = counting_as_sql(monkeypatch)
    assert list(Book.objects.filter(pk__in=[])) == []
    assert list(Book.objects.filter(pk__in=[])) == []
    assert len(calls) <= 1  # provably empty: at most one compile, maybe none


def test_ineligible_shapes_fall_back(monkeypatch):
    """Joins, select_related and annotations compile normally and never cache."""
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(author__name="alice"))
    list(Book.objects.select_related("author")[:5])
    list(Author.objects.annotate(n=Count("books")).order_by("pk"))
    assert len(calls) == 3
    assert not _SHAPE_CACHE  # nothing was even marked


def test_transforming_lookup_cached_when_params_check_out(monkeypatch):
    """contains: process_rhs() already returns the '%t%' param, so the
    self-check passes and the shape caches like any whitelisted lookup."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(title__contains="t1")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [b.pk for b in Book.objects.filter(title__contains="t1")] == expected
    assert len(calls) == 1  # verified once, hit the second time


def test_undisclosed_param_marks_shape_left_to_django():
    """A lookup whose as_sql adds params process_rhs() doesn't report fails
    the self-check: the shape is marked and later queries compile normally."""
    from django.db.models import Lookup

    class Marker(Lookup):
        lookup_name = "with_marker"

        def as_sql(self, compiler, connection):
            lhs, lhs_params = self.process_lhs(compiler, connection)
            rhs, rhs_params = self.process_rhs(compiler, connection)
            # A real param the rhs never disclosed: (0 = 0) so the query
            # still matches the same rows - exactly like stock.
            return f"{lhs} = {rhs} AND (%s = 0)", (*lhs_params, *rhs_params, 0)

    field = Book._meta.get_field("title")
    field.register_lookup(Marker)
    try:
        with stock():
            expected = [b.pk for b in Book.objects.filter(title__with_marker="t1")]
        for _ in range(2):
            assert [b.pk for b in Book.objects.filter(title__with_marker="t1")] == expected
        assert _LEFT_TO_DJANGO in _SHAPE_CACHE.values()
    finally:
        field.class_lookups.pop("with_marker", None)


def test_values_and_values_list_hit(monkeypatch):
    with stock():
        exp_v = list(Book.objects.values("id", "title"))
        exp_vl = list(Book.objects.values_list("id", "title"))
    calls = counting_as_sql(monkeypatch)
    assert list(Book.objects.values("id", "title")) == exp_v
    assert list(Book.objects.values_list("id", "title")) == exp_vl
    n1 = len(calls)
    list(Book.objects.values("id", "title"))
    list(Book.objects.values_list("id", "title"))
    assert len(calls) == n1  # hits


def test_iterator_hits_shape_cache(monkeypatch):
    with stock():
        expected = [b.pk for b in Book.objects.filter(pages__gte=5).order_by("pk")]
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages__gte=5).order_by("pk").iterator())
    got = [b.pk for b in Book.objects.filter(pages__gte=5).order_by("pk").iterator()]
    assert got == expected
    assert len(calls) == 1


def test_get_and_first_hit(monkeypatch):
    with stock():
        b = Book.objects.filter(pages__gte=5).order_by("pk").first()
    calls = counting_as_sql(monkeypatch)
    for _ in range(3):
        got = Book.objects.filter(pages__gte=5).order_by("pk").first()
        assert got is not None and got.pk == b.pk
    assert len(calls) <= 1


def test_mutated_query_recompiles(monkeypatch):
    """add_q changes the where tree: the new shape compiles fresh (iterator()
    bypasses _result_cache, so the mutation is observable)."""
    calls = counting_as_sql(monkeypatch)
    qs = Book.objects.filter(pages__gte=5)
    list(qs.iterator())
    qs.query.add_q(Q(title="x"), "and")
    list(qs.iterator())
    assert len(calls) == 2


def test_nested_q_objects_hit(monkeypatch):
    """Q-objects make nested where nodes: still structural, still shared."""

    def make(n):
        return list(Book.objects.filter(Q(pages=n) | Q(title="t1")).order_by("pk"))

    with stock():
        expected = [b.pk for b in make(3)]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in make(3)] == expected
    assert [b.pk for b in make(9)] == [b.pk for b in make(9)]  # runs
    assert len(calls) == 1


def test_extra_parts_are_shape_ineligible(monkeypatch):
    """.extra() puts tables/order_by in extra_tables/extra_order_by, not
    query.extra: all of it must bail the shape cache. (Django suite:
    queries.tests.Queries5Tests.test_ordering_with_extra)"""
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages__gte=0).extra(order_by=["-pages"]))
    list(Book.objects.filter(pages__gte=0).extra(tables=["testapp_author"]))
    list(Book.objects.filter(pages__gte=0).extra(order_by=["pages"]))
    assert len(calls) == 3
    assert not _SHAPE_CACHE


def test_shape_hit_replays_alias_bookkeeping():
    """as_sql() joins the base table into alias_map/alias_refcount; a hit
    must leave the query identically bookkept. (Django suite:
    queries.tests.Queries1Tests.test_tickets_2076_7256)"""
    list(Book.objects.order_by("pk"))  # warm the shape
    qs = Book.objects.order_by("pk")
    list(qs)  # hit: as_sql skipped
    assert len(qs.query.alias_map) == 1
    assert qs.query.alias_refcount[qs.query.model._meta.db_table] == 1


def test_combinator_values_falls_back(monkeypatch):
    """union().values() selects more columns than a col-plan can express;
    must fall back to stock, not crash. (Django suite:
    queries.test_qs_combinators...order_on_annotation)"""
    with stock():
        expected = [
            d["pages"]
            for d in Book.objects.filter(pages__gte=6)
            .union(Book.objects.filter(pages__lte=5))
            .order_by("pages")
            .values("pages")
        ]
    assert [
        d["pages"]
        for d in Book.objects.filter(pages__gte=6)
        .union(Book.objects.filter(pages__lte=5))
        .order_by("pages")
        .values("pages")
    ] == expected


def test_results_match_stock_broadly():
    """Every whitelisted shape produces stock-identical output."""
    shapes = [
        lambda: list(Book.objects.filter(pages=3)),
        lambda: list(Book.objects.filter(pages__gt=10, pages__lt=50)),
        lambda: list(Book.objects.filter(title__in=["t1", "t2", "t3"])),
        lambda: list(Book.objects.filter(flag=True)),
        lambda: list(Book.objects.filter(flag=False)),
        lambda: list(Book.objects.filter(doc__isnull=True)),
        lambda: list(Book.objects.order_by("-pages")[:7]),
        lambda: list(Book.objects.filter(author__pk=1)),
        lambda: list(Book.objects.filter(author_id=1)),
        lambda: list(Book.objects.all()[:0]),
    ]
    for make in shapes:
        with stock():
            expected = [b.pk for b in make()]
        for _ in range(2):  # miss then hit
            assert [b.pk for b in make()] == expected


def test_meta_ordering_change_recompiles(monkeypatch):
    """Model._meta.ordering applies at compile time (it's never stored on the
    query), so mutating it must not be served a stale cached statement.
    (Django suite: admin_filters.test_relatedfieldlistfilter_*_default_ordering)"""
    list(Book.objects.all())  # warm the unordered shape
    monkeypatch.setattr(Book._meta, "ordering", ("title",))
    titles = [b.title for b in Book.objects.all()]
    assert titles == sorted(titles)


def test_shape_hit_uses_callers_connection():
    """The cached compiler bound the connection that compiled the shape; a hit
    in a different thread must rebind that thread's wrapper. (Django suite:
    test_utils...test_disallowed_thread_database_connection)"""
    seen = {}

    def check(compile_fn, query):
        seen[compile_fn] = (compile_fn(query, "default")[0].connection, connections["default"])

    list(Book.objects.filter(pages__gt=1))  # warm both caches in this thread
    qs = Book.objects.filter(pages__gt=1)
    shaped_hit = shaped_compile(qs.query, "default")
    assert shaped_hit[0].connection is connections["default"]
    cached = cached_compile(qs.query, "default")
    assert cached[0].connection is connections["default"]

    t = threading.Thread(
        target=check, args=(shaped_compile, Book.objects.filter(pages__gt=1).query)
    )
    t.start()
    t.join()
    t = threading.Thread(target=check, args=(cached_compile, qs.query))
    t.start()
    t.join()
    for bound, expected in seen.values():
        assert bound is expected
        assert bound is not connections["default"]
