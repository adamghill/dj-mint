"""compile_query() + execute_compiled(): each query is compiled once, to the same
SQL as stock, without side effects on the queryset's Query."""

import pytest
from django.db import connection
from django.db.models import Count, FilteredRelation, Q
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import CaptureQueriesContext

import dj_mint
from helpers import stock
from testapp.models import Author, Book

SHAPES = {
    "plain": lambda: list(Book.objects.all()),
    "select_related": lambda: list(Book.objects.select_related("author")),
    "nested": lambda: list(Book.objects.select_related("author__profile")),
    "annotate": lambda: list(Author.objects.annotate(n=Count("books")).order_by("pk")),
    "filtered_relation": lambda: list(
        Author.objects.annotate(t1=FilteredRelation("books", condition=Q(books__title="t1")))
        .select_related("t1")
        .order_by("pk")
    ),
    "values": lambda: list(Book.objects.values("id", "title")),
    "values_list": lambda: list(Book.objects.values_list("id", "doc")),
    "flat": lambda: list(Book.objects.values_list("id", flat=True)),
    "union": lambda: list(
        Book.objects.filter(pages__lt=3)
        .values("id")
        .union(Book.objects.filter(pages=9).values("id"))
    ),
    "serialize": lambda: list(dj_mint.serialize(Book.objects.select_related("author"))),
}


def executed_sql(make):
    with CaptureQueriesContext(connection) as ctx:
        make()
    return [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("make", SHAPES.values(), ids=SHAPES.keys())
def test_same_sql_as_stock(make):
    with stock():
        expected = executed_sql(SHAPES["select_related"] if make is SHAPES["serialize"] else make)
    assert executed_sql(make) == expected


REUSED = {
    "select_related": lambda: Book.objects.select_related("author__profile"),
    "annotate": lambda: Author.objects.annotate(n=Count("books")),
    "values": lambda: Book.objects.select_related("author").values("id", "author__name"),
}


def refcounts_after_evaluating(qs, times=3):
    for _ in range(times):
        list(qs.iterator())
    return dict(qs.query.alias_refcount)


@pytest.mark.parametrize("make", REUSED.values(), ids=REUSED.keys())
def test_evaluating_leaves_query_refcounts_as_stock_does(make):
    # Evaluating a queryset must not bump its Query's join refcounts; leaked
    # refcounts change the SQL of later clones and subqueries.
    with stock():
        expected = refcounts_after_evaluating(make())
    assert refcounts_after_evaluating(make()) == expected


def test_empty_result_set():
    assert list(Book.objects.filter(pk__in=[]).select_related("author")) == []
    assert list(Book.objects.filter(pk__in=[]).values("id")) == []
    assert list(dj_mint.serialize(Book.objects.filter(pk__in=[]))) == []


@pytest.mark.parametrize("name", ["plain", "select_related", "annotate", "values", "serialize"])
def test_get_select_runs_once(name, monkeypatch):
    calls = []
    get_select = SQLCompiler.get_select

    def counting(self, *args, **kwargs):
        calls.append(self)
        return get_select(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "get_select", counting)
    SHAPES[name]()
    assert len(calls) == 1


def test_iterator_reuses_compiled_sql(monkeypatch):
    """Repeating iterator() on the same queryset compiles once; a changed
    query recompiles. The per-query cache exists because iterator() bypasses
    _result_cache."""
    calls = []
    as_sql = SQLCompiler.as_sql

    def counting(self, *args, **kwargs):
        calls.append(self)
        return as_sql(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "as_sql", counting)
    qs = Book.objects.select_related("author").order_by("pk")
    rows1 = list(qs.iterator())
    assert len(calls) == 1
    rows2 = list(qs.iterator())
    assert [b.pk for b in rows2] == [b.pk for b in rows1]
    assert len(calls) == 1  # fingerprint hit: get_compiler + as_sql skipped

    # In-place query mutation must invalidate: same Query object, new SQL.
    qs.query.add_q(Q(pages__lt=0), "and")
    rows3 = list(qs.iterator())
    assert rows3 == []
    assert len(calls) == 2

    # And limit changes.
    qs2 = Book.objects.order_by("pk")
    list(qs2.iterator())
    qs2.query.set_limits(0, 1)
    assert len(list(qs2.iterator())) == 1


def test_iterator_compile_cache_is_per_query():
    """A cache entry lives on its Query object; clones and other querysets
    don't share it. (select_related: shape-ineligible, so the per-query
    cache is the one that runs.)"""
    qs1 = Book.objects.select_related("author").order_by("pk")
    qs2 = Book.objects.select_related("author").order_by("pk")
    list(qs1.iterator())
    assert qs1.query._dj_mint_compile is not None
    assert not hasattr(qs2.query, "_dj_mint_compile")
    list(qs1.filter(pages__gte=0).iterator())  # a clone: separate Query
    assert qs1.query._dj_mint_compile is not None


def test_iterator_compile_cache_matches_stock_results():
    for qs in (
        Book.objects.all(),
        Book.objects.select_related("author"),
        Book.objects.filter(pages__gt=0).order_by("-pages"),
        Book.objects.values("id", "title"),
    ):
        with stock():
            expected = [b.pk if hasattr(b, "pk") else b for b in qs.iterator()]
        for _ in range(3):  # cache warm, hit, hit
            got = [b.pk if hasattr(b, "pk") else b for b in qs.iterator()]
            assert got == expected
