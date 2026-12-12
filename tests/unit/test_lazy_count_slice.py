"""count() of a sliced queryset is served from the shape cache, keyed by the whole shape."""

import django
import pytest
from django.db import connection
from django.db.models import Count
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from helpers import stock
from testapp.models import Book

B = Book.objects


def counts(degenerate=True):
    return [
        B.filter(pages__gt=1)[:3].count(),
        B.filter(pages__gt=1)[:5].count(),
        B.filter(pages__gt=1)[2:5].count(),
        B.filter(pages__gt=1)[1000:].count(),
        B.filter(pages__gt=1).order_by("-pages")[:3].count(),
        B.filter(pages__gt=2)[:3].count(),
        B.filter(pk__in=[])[:3].count(),
        B.all()[:2].count(),
        *([B.filter(pages__gt=1)[3:3].count()] if degenerate else []),
    ]


def sql_of(fn):
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as ctx:
        out = fn()
    return out, [q["sql"] for q in ctx.captured_queries]


def test_sliced_counts_match_stock_cold_and_warm(data):
    runs = [sql_of(counts) for _ in range(3)]
    with stock():
        expected = sql_of(counts)
    assert runs == [expected] * 3


def test_warm_sliced_count_builds_no_query(data, monkeypatch):
    counts(degenerate=False)
    realized = []
    original = lazy.LazyQuerySet._realize

    def spy(self):
        if self._realized is None:
            realized.append(1)
        return original(self)

    monkeypatch.setattr(lazy.LazyQuerySet, "_realize", spy)
    counts(degenerate=False)
    assert not realized


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_limits_do_not_share_an_entry(limit, data):
    got = [B.order_by("pk")[:n].count() for n in (1, 2, 3, limit)]
    with stock():
        expected = [B.order_by("pk")[:n].count() for n in (1, 2, 3, limit)]
    assert got == expected


def grouped_counts():
    qs = B.values("flag").annotate(n=Count("id"))
    # Ordering by a column outside the grouping changes the GROUP BY, so these differ.
    return [qs.order_by("id").count(), qs.order_by("-n").count(), qs.count()]


def test_grouped_counts_do_not_share_an_entry_across_orderings(data):
    got = [grouped_counts() for _ in range(3)]
    with stock():
        expected = grouped_counts()
    if django.VERSION >= (6, 1):  # older versions drop the ordering before counting
        assert expected[0] != expected[1]  # otherwise this test proves nothing
    assert got == [expected] * 3
