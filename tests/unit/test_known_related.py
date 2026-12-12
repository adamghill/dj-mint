"""Related-manager reads (`author.books.all()`): the queryset carries `_known_related_objects`, and
each fetched row must get the owner attached exactly as stock ModelIterable attaches it."""

import re

import pytest
from django.db import connection
from django.db.models import Count, F, Value
from django.test.utils import CaptureQueriesContext

from dj_mint import iterables
from fuzz_helpers import create_rows
from helpers import stock
from testapp.models import Author, Book, Gadget, Place, Restaurant

B = Book.objects


@pytest.fixture(scope="module", autouse=True)
def rows():
    cleanup = create_rows()
    yield
    cleanup()


def owners():
    """The related instances every case reads through: fetched once, shared by mint and stock
    runs, so the comparison can check that the *same* owner object is attached."""
    a1 = Author.objects.get(name="alice")
    a2 = Author.objects.get(name="2.0")
    maker = Author.objects.get(name="1")
    g = Gadget.objects.get(slug="g1")
    return {
        "a1": a1,
        "a2": a2,
        "maker": maker,
        "g": g,
        "place": Place.objects.get(name="p1"),
        "rest": Restaurant.objects.get(name="p2"),
        "ref": Gadget.objects.get(slug="g2"),
    }


CASES = {
    "all": lambda o: o["a1"].books.all(),
    "slice": lambda o: o["a1"].books.order_by("pk")[:3],
    "offset": lambda o: o["a1"].books.order_by("-pk")[5:9],
    "filter": lambda o: o["a1"].books.filter(pages__lt=30),
    "exclude": lambda o: o["a1"].books.exclude(pages__gt=3).order_by("title"),
    "empty": lambda o: o["a1"].books.filter(pages__lt=0),
    "none": lambda o: o["a1"].books.none(),
    "other-author": lambda o: o["a2"].books.all(),
    "iterator": lambda o: o["a1"].books.order_by("pk")[:7].iterator(),
    "iterator-chunked": lambda o: o["a1"].books.order_by("pk")[:7].iterator(chunk_size=2),
    # The iterable on its own, unchunked: MintModelIterable's generator path.
    "iterable": lambda o: (lambda qs: qs._iterable_class(qs))(o["a1"].books.order_by("pk")[:4]),
    "first": lambda o: [o["a1"].books.order_by("pk").first()],
    "last": lambda o: [o["a1"].books.last()],
    "get": lambda o: [o["a1"].books.get(pages=4)],
    # select_related() already cached the relation: the owner must not replace it.
    "select_related": lambda o: o["a1"].books.select_related("author")[:3],
    # A deferred FK column: stock skips the row rather than loading the column.
    "only": lambda o: o["a1"].books.only("title")[:3],
    "only-with-fk": lambda o: o["a1"].books.only("title", "author")[:3],
    "defer-fk": lambda o: o["a1"].books.defer("author")[:3],
    "annotate": lambda o: o["a1"].books.annotate(p=F("pages") + 1, v=Value(2))[:3],
    "annotate-aggregate": lambda o: o["a1"].books.annotate(n=Count("author__books"))[:2],
    "prefetch": lambda o: o["a1"].books.prefetch_related("author__books").order_by("pk")[:2],
    "distinct": lambda o: o["a1"].books.distinct().order_by("pk")[:3],
    "reverse": lambda o: o["a1"].books.order_by("pk").reverse()[:3],
    # qs1 | qs2 merges the known objects; rows whose key is missing (KeyError) are left alone.
    "or-two-managers": lambda o: (o["a1"].books.all() | o["a2"].books.all()).order_by("pk")[:200],
    "or-plain": lambda o: (o["a2"].books.all() | B.filter(pages__lt=3)).order_by("pk"),
    "and-plain": lambda o: (o["a1"].books.all() & B.filter(pages__lt=3)).order_by("pk"),
    # Other relation kinds.
    "gadget-maker": lambda o: o["maker"].gadgets.all(),
    "self-fk": lambda o: o["g"].children.all(),
    "to-field": lambda o: o["ref"].refs.all(),
    "place": lambda o: o["place"].gadgets.all(),
    "inherited-place": lambda o: o["rest"].gadgets.all(),
    "inherited-place-sr": lambda o: o["rest"].gadgets.select_related("place", "maker"),
}


def snapshot(make, o):
    """Rows, each row's __dict__/_state, the identity of every cached related object, and the
    SQL. Related objects are compared by identity: the point is *which* object got attached."""
    owner_ids = {id(v): k for k, v in o.items()}
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as ctx:
        try:
            objs = list(make(o))
        except Exception as e:
            return type(e), [], []
    out = []
    for obj in objs:
        d = {k: v for k, v in obj.__dict__.items() if k != "_state"}
        st = obj._state
        cache = st.__dict__.get("fields_cache")
        if cache is not None:
            cache = {
                k: (owner_ids.get(id(v), "other"), type(v).__name__, getattr(v, "pk", v))
                for k, v in cache.items()
            }
        out.append((type(obj), d, st.adding, st.db, cache))
    sql = [re.sub(r"_django_curs_\d+_sync_\d+", "CURS", q["sql"]) for q in ctx.captured_queries]
    return out, sql


def owner_state(o):
    """Side effects on the owners themselves (a reverse one-to-one cache, a fields_cache)."""
    return {k: sorted(v._state.__dict__.get("fields_cache", {})) for k, v in o.items()}


@pytest.mark.parametrize("name", list(CASES))
def test_same_as_stock(name):
    # Fresh owners per run: a case may cache onto its owner (prefetch_related).
    mint = []
    for _ in range(3):  # cold, then warm
        o = owners()
        mint.append((snapshot(CASES[name], o), owner_state(o)))
    with stock():
        o = owners()
        expected = (snapshot(CASES[name], o), owner_state(o))
    assert mint == [expected] * 3


@pytest.mark.parametrize("name", ["all", "slice", "filter", "iterator", "gadget-maker", "to-field"])
def test_served_by_mint(name, monkeypatch):
    """The fast path serves these: no fallback to stock ModelIterable."""
    fallbacks = []
    stock_iter = iterables.STOCK_ITER[iterables.ModelIterable]
    monkeypatch.setitem(
        iterables.STOCK_ITER,
        iterables.ModelIterable,
        lambda it: fallbacks.append(it.last_reason) or stock_iter(it),
    )
    o = owners()
    objs = list(CASES[name](o))
    assert objs
    assert fallbacks == []


@pytest.mark.parametrize("name", ["iterator", "iterator-chunked", "iterable"])
def test_attached_before_each_row_is_yielded(name):
    """Stock attaches the owner before yielding the row, not after the caller has seen it."""

    def seen(o):
        return [
            (obj.pk, dict(obj._state.__dict__.get("fields_cache", {})).get("author") is o["a1"])
            for obj in CASES[name](o)
        ]

    got = seen(owners())
    with stock():
        expected = seen(owners())
    assert got == expected
    assert all(attached for _, attached in got)


def test_owner_attached_without_a_query():
    """The reason the known objects exist: book.author must not query again."""
    a1 = Author.objects.get(name="alice")
    books = list(a1.books.order_by("pk")[:5])
    with CaptureQueriesContext(connection) as ctx:
        assert all(b.author is a1 for b in books)
    assert ctx.captured_queries == []
