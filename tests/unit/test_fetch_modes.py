"""Django 6.1 fetch modes (`QuerySet.fetch_mode()`): FETCH_ONE, FETCH_PEERS, FETCH_RAISE.

The mode lives on the queryset, is stamped on every instance's state, and decides what a later
lazy load does: one query per row, one batched query over the row's peers, or FieldFetchBlocked.
FETCH_PEERS reads also give every row the same list of weakrefs to the batch. Each read form below
must leave the same state, run the same SQL, and make the later load behave the same as stock."""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from dj_mint import iterables, lazy
from fuzz_helpers import instance_state
from helpers import stock
from testapp.models import Author, Book

fetch_modes = pytest.importorskip("django.db.models.fetch_modes")  # Django 6.1+
MODES = {
    "one": fetch_modes.FETCH_ONE,
    "peers": fetch_modes.FETCH_PEERS,
    "raise": fetch_modes.FETCH_RAISE,
}
A, B = Author.objects, Book.objects

FORMS = {
    "list": lambda m: list(B.fetch_mode(m).filter(pages__lt=5).order_by("pk")),
    "mode after a lazy filter": lambda m: list(B.filter(pages__lt=5).fetch_mode(m).order_by("pk")),
    "slice": lambda m: list(B.fetch_mode(m).order_by("-pk")[2:6]),
    "get": lambda m: [B.fetch_mode(m).get(pk=1)],
    "first": lambda m: [B.fetch_mode(m).order_by("pk").first()],
    "iterator": lambda m: list(B.fetch_mode(m).filter(pages__lt=5).order_by("pk").iterator()),
    "iterator chunked": lambda m: list(
        B.fetch_mode(m).filter(pages__lt=5).order_by("pk").iterator(chunk_size=2)
    ),
    "select_related": lambda m: list(
        B.fetch_mode(m).select_related("author").filter(pages__lt=5).order_by("pk")
    ),
    "select_related lazy": lambda m: list(
        B.fetch_mode(m).filter(pages__lt=5).select_related("author").order_by("pk")
    ),
    "only": lambda m: list(B.fetch_mode(m).only("title").filter(pages__lt=5).order_by("pk")),
    "annotate": lambda m: list(B.fetch_mode(m).filter(pages__lt=5).order_by("pk")[:4]),
    "related manager": lambda m: list(
        A.order_by("pk").first().books.fetch_mode(m).order_by("pk")[:4]
    ),
    "prefetch": lambda m: list(A.fetch_mode(m).prefetch_related("books").order_by("pk")),
    "in_bulk": lambda m: list(B.fetch_mode(m).in_bulk([1, 2, 3]).values()),
    "values": lambda m: list(B.fetch_mode(m).filter(pages__lt=5).values("pk", "author")),
}
# The attribute the later load touches per form (a deferred field for only()).
TOUCH = {"only": "pages", "prefetch": "profile"}


def snapshot(obj):
    return instance_state(obj) if hasattr(obj, "_state") else obj


def run(make, mode, touch):
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as ctx:
        objs = make(mode)
    snap = [snapshot(o) for o in objs]
    loaded = []
    with CaptureQueriesContext(connection) as later:
        for obj in objs[:3]:
            if not hasattr(obj, "_state"):
                continue
            try:
                value = getattr(obj, touch)
                loaded.append(getattr(value, "pk", value))
            except Exception as e:
                loaded.append(type(e).__name__)
    return snap, _sql(ctx), loaded, _sql(later)


def _sql(ctx):
    # Postgres server-side cursors are numbered per connection: not a real difference.
    return [re.sub(r"_django_curs_\d+_sync_\d+", "CURS", q["sql"]) for q in ctx.captured_queries]


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("form", list(FORMS))
def test_same_as_stock(form, mode):
    touch = TOUCH.get(form, "author")
    got = [run(FORMS[form], MODES[mode], touch) for _ in range(2)]  # cold, then warm
    with stock():
        expected = run(FORMS[form], MODES[mode], touch)
    assert got == [expected] * 2


@pytest.mark.parametrize(
    "form", ["list", "mode after a lazy filter", "slice", "get", "iterator", "related manager"]
)
def test_peers_served_by_mint(form, monkeypatch):
    """FETCH_PEERS model reads take the fast path (peers tracked per row like stock), not stock's
    ModelIterable."""
    fallbacks = []
    stock_iter = iterables.STOCK_ITER[iterables.ModelIterable]
    monkeypatch.setitem(
        iterables.STOCK_ITER,
        iterables.ModelIterable,
        lambda it: fallbacks.append(it.last_reason) or stock_iter(it),
    )
    objs = FORMS[form](MODES["peers"])
    assert objs and all(o._state.peers for o in objs)
    assert fallbacks == []


def test_peers_with_select_related_go_stock(monkeypatch):
    """select_related() under FETCH_PEERS keeps one peer list per relation: stock builds those."""
    reasons = []
    stock_iter = iterables.STOCK_ITER[iterables.ModelIterable]
    monkeypatch.setitem(
        iterables.STOCK_ITER,
        iterables.ModelIterable,
        lambda it: reasons.append(it.last_reason) or stock_iter(it),
    )
    list(B.fetch_mode(MODES["peers"]).select_related("author").filter(pages__lt=3))
    list(B.fetch_mode(MODES["peers"]).filter(pages__lt=3).select_related("author"))
    assert reasons == ["fetch mode tracks peers"] * 2


def test_peers_chain_records_lazily():
    """The mode doesn't keep a chain off the lazy layer (only select_related does)."""
    assert isinstance(B.fetch_mode(MODES["peers"]).filter(pages__lt=3), lazy.LazyQuerySet)


@pytest.mark.parametrize("mode", list(MODES))
def test_iterator_without_chunked_reads(mode, monkeypatch):
    """A backend without chunked reads takes the unchunked iterator() paths (lazy and not). Stock
    still opens the chunked cursor (DECLARE on Postgres) and fetches everything."""
    monkeypatch.setattr(connection.features, "can_use_chunked_reads", False)
    for make in (
        lambda m: list(B.fetch_mode(m).filter(pages__lt=5).order_by("pk").iterator()),
        lambda m: list(B.filter(pages__lt=5).fetch_mode(m).order_by("pk").iterator()),
        lambda m: list(B.filter(pages__lt=5).values("pk", "title").iterator()),  # lazy values
    ):
        got = [run(make, MODES[mode], "author") for _ in range(2)]
        with stock():
            expected = run(make, MODES[mode], "author")
        assert got == [expected] * 2
