"""prefetch_related() as a lazy op: same rows, same prefetched objects, same SQL as stock."""

import re

import pytest
from django.db import connection
from django.db.models import Prefetch
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from helpers import stock
from testapp.models import Author, Book

B, A = Book.objects, Author.objects


def authors_of(books):
    return [(b.pk, b.author.pk if b.author_id else None) for b in books]


def books_of(authors):
    return [(a.pk, sorted(x.pk for x in a.books.all())) for a in authors]


CASES = {
    "fk": lambda: authors_of(B.filter(pages__lt=5).order_by("pk").prefetch_related("author")),
    "fk-before-filter": lambda: authors_of(
        B.prefetch_related("author").filter(pages__lt=5).order_by("pk")
    ),
    "reverse": lambda: books_of(A.filter(pk__lte=3).order_by("pk").prefetch_related("books")),
    "Prefetch": lambda: books_of(
        A.order_by("pk").prefetch_related(Prefetch("books", queryset=B.filter(pages__lt=5)))
    ),
    "two-calls": lambda: authors_of(
        B.prefetch_related("author").prefetch_related("author__books").order_by("pk")
    ),
    "cleared": lambda: [b.pk for b in B.prefetch_related("author").prefetch_related(None)],
    "sliced": lambda: authors_of(B.order_by("pk")[:3].prefetch_related("author")),
    "get": lambda: B.prefetch_related("author").get(pk=1).author.pk,
    "first": lambda: B.prefetch_related("author").order_by("pk").first().author.pk,
    "count": lambda: B.prefetch_related("author").filter(pages__lt=5).count(),
    "exists": lambda: B.prefetch_related("author").filter(pages__lt=5).exists(),
    "iterator-chunked": lambda: authors_of(
        B.prefetch_related("author").order_by("pk").iterator(chunk_size=2)
    ),
    "iterator-unchunked": lambda: list(B.prefetch_related("author").iterator()),
    "values-then-prefetch": lambda: list(B.values("pk").prefetch_related("author")),
    "prefetch-then-values": lambda: list(B.prefetch_related("author").values("pk")),
    "prefetch-then-values_list": lambda: list(B.prefetch_related("author").values_list("pk")),
    "unknown-lookup": lambda: list(B.prefetch_related("nope")),
    "bad-type": lambda: list(B.prefetch_related(1)),
    "empty-call": lambda: [b.pk for b in B.prefetch_related().order_by("pk")],
    "only": lambda: authors_of(B.only("title", "author").prefetch_related("author").order_by("pk")),
    "select_related-and-prefetch": lambda: authors_of(
        B.select_related("author").prefetch_related("author__books").order_by("pk")
    ),
    "len-twice": lambda: (lambda qs: (len(qs), len(qs), authors_of(qs)))(
        B.prefetch_related("author").order_by("pk")
    ),
}


def snapshot(fn):
    connection.queries_log.clear()
    try:
        with CaptureQueriesContext(connection) as ctx:
            out = fn()
    except Exception as e:
        return type(e), []
    # Postgres server-side cursors are numbered per connection: not part of the comparison.
    return out, [
        re.sub(r"_django_curs_\d+_sync_\d+", "CURS", q["sql"]) for q in ctx.captured_queries
    ]


@pytest.mark.parametrize("name", list(CASES))
def test_same_as_stock(name, data):
    mint = [snapshot(CASES[name]) for _ in range(3)]  # cold, then warm
    with stock():
        expected = snapshot(CASES[name])
    assert mint == [expected] * 3


@pytest.mark.parametrize("name", ["fk", "reverse", "sliced", "get"])
def test_outer_query_is_not_realized_when_warm(name, data, monkeypatch):
    CASES[name]()
    realized = []
    original = lazy.LazyQuerySet._realize

    def spy(self):
        if self._realized is None:
            realized.append(name)
        return original(self)

    monkeypatch.setattr(lazy.LazyQuerySet, "_realize", spy)
    CASES[name]()
    CASES[name]()
    assert not realized


def test_the_chain_carries_its_lookups(data):
    qs = B.filter(pages__lt=5).prefetch_related("author").order_by("pk")[:3]
    assert qs._prefetch_related_lookups == ("author",)
    assert B.prefetch_related("author").prefetch_related(None)._prefetch_related_lookups == ()
