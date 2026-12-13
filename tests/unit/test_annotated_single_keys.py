"""count()/exists() over an annotated chain are cached under the chain's whole lazy shape.

Two chains can differ only in what an alias computes: `n=Count("books")` vs
`n=Sum("books__pages")`, both filtered `n__gte=t`. Their where trees name the same alias and
take the same param, so a key built from the where alone (like a plain count()'s) gives the
second chain the first one's SQL. The fuzzer can't build this: each fuzz alias has one fixed
expression.
"""

import pytest
from django.db.models import Count, F, Max, Sum

from helpers import stock
from testapp.models import Author, Book

PAIRS = {
    "aggregate having": (
        lambda t: Author.objects.annotate(n=Count("books")).filter(n__gte=t),
        lambda t: Author.objects.annotate(n=Sum("books__pages")).filter(n__gte=t),
    ),
    "aggregate kind": (
        lambda t: Author.objects.annotate(n=Max("books__pages")).filter(n__gte=t),
        lambda t: Author.objects.annotate(n=Count("books__pages")).filter(n__gte=t),
    ),
    "plain column": (
        lambda t: Book.objects.annotate(x=F("pages")).filter(x__lte=t),
        lambda t: Book.objects.annotate(x=F("id")).filter(x__lte=t),
    ),
}


def _threshold(first, second, kind):
    """A threshold at which stock gives the two chains different answers."""
    with stock():
        for t in range(0, 60):
            a, b = (getattr(make(t), kind)() for make in (first, second))
            if a != b:
                return t
    pytest.skip("no threshold separates the two chains on this data")


@pytest.mark.parametrize("kind", ["count", "exists"])
@pytest.mark.parametrize("pair", list(PAIRS))
def test_same_alias_different_expression_never_share_sql(data, pair, kind):
    first, second = PAIRS[pair]
    t = _threshold(first, second, kind)
    with stock():
        expected = [getattr(make(t), kind)() for make in (first, second)]
    for _ in range(4):  # cold, fill, then served from the cache - in both orders
        assert [getattr(make(t), kind)() for make in (first, second)] == expected
        assert [getattr(make(t), kind)() for make in (second, first)] == expected[::-1]
