"""Subqueries (Subquery, Exists, OuterRef, a queryset as a filter value) never reach the shape
cache, so the lazy layer hands them to stock at once instead of recording, building and then
rebuilding them. Same results and SQL as stock, and the lazy machinery is provably skipped."""

import re

import pytest
from django.db import connection
from django.db.models import Count, Exists, F, Model, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from helpers import state, stock
from testapp.models import Author, Book

A, B = Author.objects, Book.objects


def first_pages():
    return Subquery(B.filter(author=OuterRef("pk")).order_by("pk").values("pages")[:1])


def has_book(pages):
    return Exists(B.filter(author=OuterRef("pk"), pages=pages))


def rows(qs):
    return [state(o) if isinstance(o, Model) else o for o in qs]


CASES = {
    "annotate Subquery": lambda: A.annotate(m=first_pages()).order_by("pk"),
    "annotate Exists": lambda: A.annotate(e=has_book(1)).order_by("pk"),
    "alias Exists then filter": lambda: A.alias(e=has_book(1)).filter(e=True).order_by("pk"),
    "nested in Coalesce": lambda: A.annotate(m=Coalesce(first_pages(), Value(-1))).order_by("pk"),
    "nested in Q": lambda: A.annotate(e=Q(has_book(1)) | Q(name="x")).order_by("pk"),
    "after a lazy filter": lambda: A.filter(pk__lte=5).annotate(m=first_pages()).order_by("pk"),
    "lazy filter after": lambda: A.annotate(m=first_pages()).filter(pk__lte=5).order_by("pk"),
    "with an ordinary annotate": lambda: A.annotate(n=Count("books"), m=first_pages()).order_by(
        "pk"
    ),
    "values": lambda: A.annotate(m=first_pages()).values("name", "m").order_by("pk"),
    "filter Exists": lambda: A.filter(has_book(1)).order_by("pk"),
    "exclude Exists": lambda: A.exclude(has_book(1)).order_by("pk"),
    "filter OuterRef chain": lambda: A.filter(
        Exists(B.filter(author=OuterRef("pk")).filter(pages__lt=3).values("pk"))
    ).order_by("pk"),
    "in queryset": lambda: B.filter(pages__lt=3, author__in=A.filter(name="alice")).order_by("pk"),
    "in lazy queryset after filter": lambda: (
        B.filter(pages__lt=3).filter(author__in=A.filter(name="alice")).order_by("pk")
    ),
    "in values queryset": lambda: B.filter(author__in=A.filter(name="alice").values("pk"))[:3],
    "Q with Exists": lambda: A.filter(Q(has_book(1)) | Q(name="bob")).order_by("pk"),
    "related manager annotate": lambda: (
        A.get(name="alice")
        .books.annotate(m=Subquery(A.filter(pk=OuterRef("author")).values("name")[:1]))
        .order_by("pk")[:3]
    ),
    "count": lambda: [A.annotate(m=first_pages()).filter(m__gte=0).count()],
    "exists": lambda: [A.filter(has_book(1)).exists()],
    # Stock's call-time errors, unchanged.
    "conflicting name": lambda: A.annotate(name=first_pages()),
    "non-expression": lambda: A.annotate(first_pages(), 1),
    "sliced then filter": lambda: A.all()[:1].filter(has_book(1)),
}


def snapshot(make):
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as ctx:
        try:
            out = rows(make())
        except Exception as e:
            return type(e), str(e), []
    return out, [
        re.sub(r"_django_curs_\d+_sync_\d+", "CURS", q["sql"]) for q in ctx.captured_queries
    ]


@pytest.mark.parametrize("name", list(CASES))
def test_same_as_stock(name):
    got = [snapshot(CASES[name]) for _ in range(2)]  # cold, then warm
    with stock():
        expected = snapshot(CASES[name])
    assert got == [expected] * 2


@pytest.mark.parametrize(
    "make",
    [
        lambda: A.annotate(m=first_pages()),
        lambda: A.annotate(e=has_book(1)),
        lambda: A.alias(e=has_book(1)),
        lambda: A.annotate(m=Coalesce(first_pages(), Value(-1))),
        lambda: A.annotate(e=Q(has_book(1)) | Q(name="x")),
        lambda: A.annotate(q=B.filter(author=OuterRef("pk")).values("pk")[:1]),
        lambda: A.annotate(n=F("pk") + 1).annotate(m=first_pages()),
    ],
    ids=["Subquery", "Exists", "alias", "Coalesce", "Q", "queryset", "after a lazy annotate"],
)
def test_subquery_annotations_skip_the_lazy_record(make, monkeypatch):
    """No scratch-query check, no recorded op: the annotation goes to stock as given."""
    seen = []
    original = lazy.record._check_annotations
    monkeypatch.setattr(
        lazy.record,
        "_check_annotations",
        lambda model, prior, items, select: (
            seen.extend(alias for alias, _ in items),
            original(model, prior, items, select),
        )[1],
    )
    qs = make()
    assert not {"m", "e", "q"} & set(seen)  # only an earlier, ordinary annotate may record
    assert not isinstance(qs, lazy.LazyQuerySet)


@pytest.mark.parametrize(
    ("make", "skipped"),
    [
        (lambda: B.filter(author=OuterRef("pk")), "author"),
        (lambda: B.filter(author__in=A.filter(name="alice")), "author__in"),
        (lambda: A.filter(has_book(1), name="alice"), "name"),
        (lambda: A.exclude(Exists(B.filter(author=OuterRef("pk"))), name="x"), "name"),
        (lambda: B.filter(pages__lt=3).filter(author__in=A.all()), "author__in"),
    ],
    ids=["OuterRef", "in queryset", "Exists", "exclude Exists", "after a lazy filter"],
)
def test_subquery_filters_skip_resolution(make, skipped, monkeypatch):
    """A filter() holding a subquery anywhere (kwarg value or positional) goes to stock before
    any of its kwargs are resolved."""
    seen = []
    original = lazy.resolve._resolve_specs
    monkeypatch.setattr(
        lazy.record, "_resolve_specs", lambda *a, **k: (seen.extend(a[1]), original(*a, **k))[1]
    )
    qs = make()
    assert not isinstance(qs, lazy.LazyQuerySet)
    assert skipped not in seen  # only an earlier, ordinary filter may have been resolved


def test_ordinary_annotations_still_record():
    """The guard is specific: a plain expression keeps the lazy path."""
    assert isinstance(A.annotate(n=F("pk") + 1), lazy.LazyQuerySet)
    assert isinstance(A.annotate(e=Q(name="x")), lazy.LazyQuerySet)
    assert isinstance(B.filter(pages__lt=3, title="x"), lazy.LazyQuerySet)
