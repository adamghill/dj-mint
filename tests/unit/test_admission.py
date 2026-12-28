"""Second-sight admission (cache.SeenSet): a shape is cached on its second use, not its first.

Filling an entry - compile, verify the derived params against Django's, detach the compiler - costs
more than stock's own compile, so a shape used once (a new pagination offset, a one-off report,
more distinct shapes than the cache holds) ran ~1.6x slower than stock and pushed a hot entry out.
The first sight now records only the key and compiles as stock does.
"""

import re

import pytest
from django.db import connection
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import CaptureQueriesContext

from dj_mint import cache, lazy
from dj_mint.cache import SHAPE_CACHE, set_admission
from helpers import stock
from testapp.models import Book

FORMS = {
    "list": lambda: [b.pk for b in Book.objects.filter(pages__gte=1).order_by("pk")[:4]],
    "values": lambda: list(Book.objects.filter(pages__gte=1).order_by("pk").values("id", "title")),
    "values_list": lambda: list(Book.objects.filter(pages__lt=9).values_list("pk", flat=True)),
    "iterator": lambda: [b.pk for b in Book.objects.filter(pages__gte=1).order_by("pk").iterator()],
    "get": lambda: Book.objects.filter(pages__gte=0).order_by("pk")[:1].get().pk,
    "first": lambda: Book.objects.filter(pages__gte=1).order_by("pk").first().pk,
    "count": lambda: Book.objects.filter(pages__gte=1).count(),
    "exists": lambda: Book.objects.filter(pages__gte=1).exists(),
}


@pytest.fixture(autouse=True)
def fresh():
    set_admission(second_sight=True)  # production's admission (conftest defaults to first use)
    SHAPE_CACHE.clear()
    lazy._forget_lazy_shapes()


@pytest.fixture
def as_sql_calls(monkeypatch):
    calls = []
    as_sql = SQLCompiler.as_sql

    def counting(self, *args, **kwargs):
        calls.append(self)
        return as_sql(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "as_sql", counting)
    return calls


def _captured(fn):
    with CaptureQueriesContext(connection) as ctx:
        out = fn()
    # Server-side cursor names carry a per-connection counter (Postgres iterator()).
    return out, [
        re.sub(r"_django_curs_\d+_sync_\d+", "CURS", q["sql"]) for q in ctx.captured_queries
    ]


@pytest.mark.parametrize("name", list(FORMS))
def test_first_sight_fills_nothing_and_matches_stock(name):
    with stock():
        expected = _captured(FORMS[name])
    assert _captured(FORMS[name]) == expected  # first sight
    assert not SHAPE_CACHE, "the first use of a shape filled the cache"
    assert _captured(FORMS[name]) == expected  # second sight: fills
    assert _captured(FORMS[name]) == expected  # third: served from the cache


@pytest.mark.parametrize("name", ["list", "values", "values_list", "first"])
def test_second_sight_fills_and_third_hits(name, as_sql_calls):
    FORMS[name]()
    FORMS[name]()
    assert SHAPE_CACHE, "the second use of a shape did not fill the cache"
    as_sql_calls.clear()
    FORMS[name]()
    assert not as_sql_calls, "a cached shape compiled again"


def test_one_off_shapes_leave_hot_entries_alone():
    hot = FORMS["list"]
    hot()
    hot()
    filled = set(SHAPE_CACHE)
    assert filled
    for offset in range(50):  # 50 pagination offsets, each seen once
        list(Book.objects.order_by("pk")[offset : offset + 2])
    assert set(SHAPE_CACHE) == filled


def test_first_sight_admission_switch():
    set_admission(second_sight=False)
    FORMS["list"]()
    assert SHAPE_CACHE


def test_production_default_is_second_sight():
    from dj_mint import cache

    assert cache.SeenSet().active
    assert cache.SHAPE_SEEN.active and lazy.build._BUILD_SEEN.active  # this module's fixture


def test_memos_off_still_serves_lazily():
    """set_limits(memos=0) switches the value memos off - including the build seen-set, which then
    must not gate (it can't remember a first sight, so every use would look like one)."""
    memos = [c for c in cache._live_caches() if c.kind == "memos"]
    old = {id(c): c.maxsize for c in memos}
    try:
        cache.set_limits(memos=0)
        with stock():
            expected = FORMS["list"]()
        for _ in range(3):
            assert FORMS["list"]() == expected
        assert any(k[2] == "lazy" for k in SHAPE_CACHE if isinstance(k, tuple) and len(k) > 2)
    finally:
        for c in memos:
            c.maxsize = old[id(c)]


# --- a lazy first sight runs the plain path -----------------------------------------------------


@pytest.mark.parametrize("name", ["list", "values", "values_list", "first"])
def test_lazy_first_sight_walks_no_shape(name, monkeypatch):
    """The lazy layer counts a chain's first sight itself and fills on the second, so the fetch
    of the first sight compiles without walking a shape (shape.plain_compile()): the walk would
    only record a sight nothing reads."""
    from dj_mint import shape

    walks = []
    real = shape.query_shape
    monkeypatch.setattr(shape, "query_shape", lambda *a, **k: walks.append(1) or real(*a, **k))
    FORMS[name]()
    assert walks == []


@pytest.mark.parametrize("name", ["count", "exists"])
def test_lazy_first_sight_count_is_plain_stock(name, monkeypatch):
    from dj_mint import single

    calls = []
    real = single.single_capture
    monkeypatch.setattr(single, "single_capture", lambda *a, **k: calls.append(1) or real(*a, **k))
    walks = []
    real_walk = single.query_shape
    monkeypatch.setattr(
        single, "query_shape", lambda *a, **k: walks.append(1) or real_walk(*a, **k)
    )
    with stock():
        expected = _captured(FORMS[name])
    assert _captured(FORMS[name]) == expected
    assert calls == [] and walks == []


def test_annotated_exists_left_to_django_stops_trying(monkeypatch):
    """exists() over a non-aggregate annotation, which mint_exists() leaves to Django. The lazy
    layer remembers mint_exists()'s decision per shape; under second-sight admission its first
    sight runs plain and fills nothing, and a verdict read from that empty entry said "served"
    forever: every later call replayed the chain into mint_exists() and walked query_shape()
    only to be told "left to Django"."""
    from django.db.models import F

    from dj_mint import single

    def run():
        return Book.objects.order_by("pk").annotate(x=F("pages") + 1).filter(pages__lt=3).exists()

    with stock():
        expected = run()
    for _ in range(4):
        assert run() == expected
    assert list(lazy.evaluate._ANN_SINGLE.values()) == [cache.LEFT_TO_DJANGO]
    walks = []
    real = single.query_shape
    monkeypatch.setattr(single, "query_shape", lambda *a: walks.append(1) or real(*a))
    for _ in range(3):
        assert run() == expected
    assert walks == []


def test_annotated_count_mint_serves_keeps_being_served():
    """The same chain's count() is one mint_count() serves: its verdict must say so once filled."""
    from django.db.models import F

    def run():
        return Book.objects.order_by("pk").annotate(x=F("pages") + 1).filter(pages__lt=3).count()

    with stock():
        expected = run()
    for _ in range(4):
        assert run() == expected
    assert list(lazy.evaluate._ANN_SINGLE.values()) == [True]
