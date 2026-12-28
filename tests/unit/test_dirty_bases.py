"""A filter() on a queryset that already carries state must not reuse a clean chain's SQL.

The lazy cache key is model + recorded ops: state already on the base (an order, a values()
selection, annotations, extra(), a lock, a sticky filter, ...) is not in it. `_lazy_class_for()`
keeps such bases off the lazy path, so a filter() on them runs stock. If it let one through, the
chain would share a key with the same ops on a pristine base and run that chain's cached SQL.

Each base is built under stock() (so it is a plain QuerySet carrying that state, whatever the
lazy layer would record), the clean chain is warmed first, then the dirty chain must match stock:
rows, instance state and SQL, or the same exception.
"""

import pytest
from django.db import connection, transaction
from django.db.models import Count, F, FilteredRelation, Q, Value
from django.db.models.functions import Lower
from django.test.utils import CaptureQueriesContext

from fuzz_helpers import create_rows, instance_state
from helpers import stock
from testapp.models import Author, Book, Gadget

B, A, G = Book.objects, Author.objects, Gadget.objects


@pytest.fixture(scope="module", autouse=True)
def rows():
    cleanup = create_rows()
    yield
    cleanup()


def _book_probe(qs):
    return qs.filter(pages__lt=500).order_by("pk")


def _evaluated(qs):
    list(qs)
    return qs


# name -> (manager, base builder run under stock(), probe applied to the base and to manager.all())
BASES = {
    # QuerySet state
    "values": (B, lambda: B.values("title"), _book_probe),
    "values_list": (B, lambda: B.values_list("pk", "title"), _book_probe),
    "values_list flat": (B, lambda: B.values_list("title", flat=True), _book_probe),
    "evaluated": (B, lambda: _evaluated(B.all()), _book_probe),
    "prefetch_related": (B, lambda: B.prefetch_related("author"), _book_probe),
    "sticky": (
        A,
        lambda: A.all()._next_is_sticky(),
        lambda qs: qs.filter(books__pages__lt=500).filter(books__pages__gte=0).order_by("pk"),
    ),
    # Query state
    "where": (B, lambda: B.filter(pk__gt=1), _book_probe),
    "order_by": (B, lambda: B.order_by("-title"), lambda qs: qs.filter(pages__lt=500)),
    "order_by expression": (
        B,
        lambda: B.order_by(Lower("title")),
        lambda qs: qs.filter(pages__lt=500),
    ),
    "reverse": (B, lambda: B.order_by("pk").reverse(), lambda qs: qs.filter(pages__lt=500)),
    "standard_ordering": (B, lambda: B.reverse(), _book_probe),
    "default_ordering": (G, lambda: G.order_by(), lambda qs: qs.filter(id__gte=0)),
    "slice": (B, lambda: B.all()[1:3], _book_probe),
    "distinct": (B, lambda: B.distinct(), _book_probe),
    "distinct fields": (
        B,
        lambda: B.order_by("title").distinct("title"),
        lambda qs: qs.filter(pages__lt=500),
    ),
    "select_related": (B, lambda: B.select_related("author"), _book_probe),
    "select_related()": (B, lambda: B.select_related(), _book_probe),
    "annotate": (B, lambda: B.annotate(v=Value(1)), _book_probe),
    "annotate F": (B, lambda: B.annotate(t=F("title")), _book_probe),
    "alias": (B, lambda: B.alias(v=Value(1)), _book_probe),
    "group_by": (
        B,
        lambda: B.values("author").annotate(n=Count("pk")),
        lambda qs: qs.filter(pages__lt=500).order_by("author"),
    ),
    "extra select": (B, lambda: B.extra(select={"x": "1"}), _book_probe),
    "extra tables": (B, lambda: B.extra(tables=["testapp_author"]), _book_probe),
    "extra order_by": (
        B,
        lambda: B.extra(order_by=["-title"]),
        lambda qs: qs.filter(pages__lt=500),
    ),
    "only": (B, lambda: B.only("title"), _book_probe),
    "defer": (B, lambda: B.defer("doc"), _book_probe),
    "union": (B, lambda: B.filter(pk=1).union(B.filter(pk=2)), _book_probe),
    "filtered relation": (
        B,
        lambda: B.annotate(fa=FilteredRelation("author", condition=Q(author__name="1"))),
        lambda qs: qs.filter(pages__lt=500).order_by("pk"),
    ),
    "select_for_update": (B, lambda: B.select_for_update(), _book_probe),
}


def _run(make):
    """Build the queryset inside the capture: filter() itself raises on a slice or a union."""
    try:
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            rows = [instance_state(r) if hasattr(r, "_state") else r for r in make()]
    except Exception as e:
        return ("raised", type(e).__name__, str(e))
    return rows, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("name", list(BASES))
def test_dirty_base_does_not_share_the_clean_chain(name):
    manager, build, probe = BASES[name]
    for _ in range(2):  # warm the clean chain's lazy shape and its first-use verification
        _run(lambda: probe(manager.all()))
    with stock():
        base = build()
        expected = _run(lambda: probe(base))
    assert type(base).__name__ == "QuerySet"
    assert _run(lambda: probe(base)) == expected
