"""count()/exists() shapes mint cannot serve are decided once, not retried on every call.

A GROUP BY count()/exists() runs SQL mint_execute_sql() has no shape for, so its capture always
comes back empty. That used to leave no verdict behind: every call repeated query_shape(), the
capture and (on lazy chains) the build. Output must stay stock's either way.
"""

from unittest import mock

import pytest
from django.db import connection
from django.db.models import Count, F, Sum
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy, single
from helpers import stock
from testapp.models import Author, Book

FORMS = {
    "sum exists": lambda: (
        Book.objects.order_by("pk").annotate(s=Sum("pages")).filter(pages__lt=3).exists()
    ),
    "sum count": lambda: (
        Book.objects.order_by("pk").annotate(s=Sum("pages")).filter(pages__lt=3).count()
    ),
    "count exists": lambda: Author.objects.annotate(n=Count("books")).exists(),
    "count count": lambda: Author.objects.annotate(n=Count("books")).filter(n__gte=0).count(),
    "F exists": lambda: Book.objects.annotate(x=F("pages") + 1).filter(pages__lt=3).exists(),
    "F count": lambda: Book.objects.annotate(x=F("pages") + 1).filter(pages__lt=3).count(),
    "alias count": lambda: Book.objects.alias(x=F("pages")).filter(x=1).count(),
}


def outcome(fn):
    with CaptureQueriesContext(connection) as ctx:
        result = fn()
    return result, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("name", FORMS)
def test_annotated_count_and_exists_match_stock(data, name):
    with stock():
        expected = outcome(FORMS[name])
    for run in ("cold", "warm", "warm again"):
        assert outcome(FORMS[name]) == expected, run


def test_grouped_count_on_a_stock_queryset_captures_once(data):
    qs = Author.objects.annotate(n=Count("books"))._realize()  # a real QuerySet: mint_count()
    with mock.patch.object(single, "single_capture", wraps=single.single_capture) as capture:
        results = [qs._chain().count() for _ in range(3)]
    with stock():
        expected = Author.objects.annotate(n=Count("books")).count()
    assert results == [expected] * 3
    assert capture.call_count == 1


@pytest.mark.parametrize("name", ["sum exists", "sum count", "count exists", "count count"])
def test_aggregate_annotated_chains_are_served_from_the_cache(data, name):
    """An annotated chain whose annotations put no params in the SQL is keyed by its whole lazy
    shape: warm, its count()/exists() compiles nothing - no realized Query, no as_sql()."""
    with stock():
        expected = outcome(FORMS[name])
    for _ in range(3):
        assert outcome(FORMS[name]) == expected
    with (
        mock.patch.object(
            SQLCompiler, "as_sql", autospec=True, side_effect=SQLCompiler.as_sql
        ) as as_sql,
        mock.patch.object(
            lazy.LazyQuerySet, "_realize", autospec=True, side_effect=lazy.LazyQuerySet._realize
        ) as realize,
    ):
        assert outcome(FORMS[name]) == expected
    assert as_sql.call_count == 0
    assert realize.call_count == 0


@pytest.mark.parametrize("name", ["F exists", "F count", "alias count"])
def test_non_aggregate_verdict_is_decided_once(data, name):
    FORMS[name]()
    with mock.patch.object(lazy.evaluate, "query_shape", wraps=lazy.evaluate.query_shape) as walk:
        FORMS[name]()
        FORMS[name]()
    # Warm: the verdict is cached, so the lazy layer itself walks no real shape. (A shape the
    # count path serves is walked by mint_count(), which lives in single.py, not here.)
    assert walk.call_count == 0
