"""setup_query_once(): the query is compiled once, and to the same SQL as stock."""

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


@pytest.mark.parametrize("name", ["select_related", "annotate", "values", "serialize"])
def test_get_select_runs_once(name, monkeypatch):
    calls = []
    get_select = SQLCompiler.get_select

    def counting(self, *args, **kwargs):
        calls.append(self)
        return get_select(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "get_select", counting)
    SHAPES[name]()
    assert len(calls) == 1
