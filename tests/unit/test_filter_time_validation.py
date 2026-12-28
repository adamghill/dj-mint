"""filter() raises and warns exactly when stock's does, warm memo or not.

Stock builds each lookup inside filter(), so a value its field can't prepare raises there (and a
naive datetime warns there). The lazy layer replays that construction on every recorded leaf,
except where it provably can't raise, warn or call user code (`lazy.resolve._plain_value_types`: an exact
int on a stock integer field, an exact str on a stock text field, through stock lookups with no
transforms). Each case first primes the leaf memo with a good value of the same type, so the
skip decision is the one a hit takes; a whitelist that is too broad shows up as a missing raise
or warning here.
"""

import datetime
import uuid
import warnings
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from dj_mint import lazy
from helpers import stock
from testapp.models import Book, Gadget

B, G = Book.objects, Gadget.objects

# (manager, lookup, a good value to prime with, a value of the same type stock rejects/warns on)
CASES = [
    # str on fields that parse it: not text fields, so never skipped
    (G, "code", str(uuid.UUID(int=1)), "not-a-uuid"),
    (G, "price", "1.50", "not-a-decimal"),
    (G, "day", "2020-01-02", "not-a-date"),
    (G, "made", "2020-01-02 03:04:05+00:00", "not-a-datetime"),
    (G, "made", "2020-01-02 03:04:05+00:00", "2020-01-02 03:04:05"),  # naive: a warning
    (G, "ratio", "1.5", "not-a-float"),
    (B, "pages", "1", "not-a-number"),
    (B, "pk", "1", "x"),
    (B, "author", "1", "x"),  # through RelatedExact to the target pk
    # the In family: one bad item among plain ones
    (B, "pk__in", [1, 2], [1, "x"]),
    (B, "pages__in", [1, 2], [1, "x"]),
    (B, "author__in", [1], [1, "x"]),
    (G, "code__in", [str(uuid.UUID(int=1))], ["not-a-uuid"]),
    # values of other types: datetimes warn when naive, Decimals/floats don't parse as ints
    (G, "made", datetime.datetime(2020, 1, 2, tzinfo=datetime.UTC), datetime.datetime(2020, 1, 2)),
    (
        G,
        "made__gt",
        datetime.datetime(2020, 1, 2, tzinfo=datetime.UTC),
        datetime.datetime(2020, 1, 2),
    ),
    (B, "pages", Decimal("1"), Decimal("NaN")),
    (B, "pages", 1.0, float("nan")),
]


def _outcome(manager, lookup, value):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            manager.filter(**{lookup: value})
            raised = None
        except (ValueError, TypeError, ValidationError) as e:
            raised = (type(e).__name__, str(e))
    return raised, [(w.category.__name__, str(w.message)) for w in caught]


@pytest.mark.parametrize(("manager", "lookup", "good", "bad"), CASES)
def test_raises_and_warns_like_stock(manager, lookup, good, bad):
    with stock():
        expected = _outcome(manager, lookup, bad)
    assert expected != (None, []), "case must raise or warn under stock"
    lazy._forget_lazy_shapes()
    assert _outcome(manager, lookup, good)[0] is None  # primes the leaf memo
    assert _outcome(manager, lookup, good)[0] is None  # a hit
    assert _outcome(manager, lookup, bad) == expected


@pytest.mark.parametrize(
    ("manager", "lookup", "value", "types"),
    [
        (B, "pk", 1, {int}),
        (B, "pages__gt", 1, {int}),
        (B, "author", 1, {int}),
        (B, "author__in", [1], {int}),
        (B, "title", "t", {str}),
        (B, "title__icontains", "t", {str}),
        (B, "author__name", "n", {str}),
        (G, "ref", "g1", {str}),  # FK to a to_field slug: the target's type
        (G, "code", str(uuid.UUID(int=1)), set()),
        (G, "made", "2020-01-02 03:04:05+00:00", set()),
        (G, "price", "1", set()),
        (B, "doc__z", 1, set()),  # a transform (JSON key)
        (B, "pages__range", (1, 2), set()),  # not in the plain lookups
    ],
)
def test_plain_value_types(manager, lookup, value, types):
    """Pins the whitelist itself: widening it needs a reason (and a case above)."""
    struct = lazy.resolve._resolve_leaf(manager.model, lookup, value)[0]
    assert lazy.resolve._plain_value_types(struct) == types
