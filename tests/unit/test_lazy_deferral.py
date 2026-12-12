"""only()/defer()/distinct() as lazy ops: same rows and SQL as stock, no Query once warm."""

import pytest
from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from helpers import state, stock
from testapp.models import Book

B = Book.objects

CASES = {
    "only": lambda: list(B.only("title").filter(pages__lt=5).order_by("pk")),
    "only-pk": lambda: list(B.only("pk").order_by("pk")),
    "defer": lambda: list(B.defer("doc").filter(pages__lt=5).order_by("pk")),
    "defer-two": lambda: list(B.defer("doc", "title").order_by("pk")),
    "only-then-values": lambda: list(B.only("title").values("pk").order_by("pk")),
    "only-select-related": lambda: list(B.only("title", "author").select_related("author")),
    "only-after-filter-slice": lambda: list(B.filter(pages__gt=0).order_by("pk").only("title")[:3]),
    "only-twice": lambda: list(B.only("title").only("pages").order_by("pk")),
    "only-then-defer": lambda: list(B.only("title", "pages").defer("pages").order_by("pk")),
    "defer-then-only": lambda: list(B.defer("title").only("title", "pages").order_by("pk")),
    "defer-none": lambda: list(B.defer("title").defer(None).order_by("pk")),
    "only-related-name": lambda: list(B.only("author__name").select_related("author")),
    "only-unknown": lambda: list(B.only("nope")),
    "only-none": lambda: list(B.only(None)),
    "values-then-only": lambda: list(B.values("title").only("title")),
    "distinct": lambda: list(B.filter(pages__lt=5).distinct().order_by("pk")),
    "distinct-then-slice": lambda: list(B.distinct().order_by("pk")[:3]),
    "slice-then-distinct": lambda: list(B.order_by("pk")[:3].distinct()),
    "distinct-or": lambda: list(B.filter(Q(pages=1) | Q(pages=2)).distinct().order_by("pk")),
    "distinct-count": lambda: B.filter(pages__lt=5).distinct().count(),
    "distinct-exists": lambda: B.filter(pages__lt=5).distinct().exists(),
    "only-count": lambda: B.only("title").filter(pages__lt=5).count(),
    "only-get": lambda: B.only("title").get(pk=1),
    "only-first": lambda: B.only("title").order_by("pk").first(),
}


def snapshot(fn):
    """Rows (with their deferred state), or the exception type, plus the SQL that ran."""
    connection.queries_log.clear()
    try:
        with CaptureQueriesContext(connection) as ctx:
            out = fn()
    except Exception as e:
        return type(e), []
    if isinstance(out, list):
        out = [state(o) if hasattr(o, "_state") else o for o in out]
    elif hasattr(out, "_state"):
        out = state(out)
    return out, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("name", list(CASES))
def test_same_as_stock(name, data):
    mint = [snapshot(CASES[name]) for _ in range(3)]  # cold, then warm
    with stock():
        expected = snapshot(CASES[name])
    assert mint == [expected] * 3


@pytest.mark.parametrize("name", ["only", "only-pk", "defer", "defer-two", "distinct"])
def test_no_query_is_realized_when_warm(name, data, monkeypatch):
    CASES[name]()  # cold: realizes once to verify against Django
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


def test_deferred_fields_are_really_deferred(data):
    """Not just equal to stock: the instances carry the deferred set the SQL implies."""
    for _ in range(2):
        book = B.only("title").order_by("pk").first()
        assert book.get_deferred_fields() == {"pages", "doc", "flag", "author_id"}
        book = B.defer("doc").order_by("pk").first()
        assert book.get_deferred_fields() == {"doc"}
