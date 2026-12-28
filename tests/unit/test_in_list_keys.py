"""Long `in` lists are keyed and classified at C speed (lazy.keys._param_vkey, shape.lookup_detail,
lazy.resolve._resolve_spec) when every item has one exact type. These pin that the fast paths stay exact:
values that compare equal but prepare differently must never share a memo slot or a shape."""

import pytest
from django.db import connection
from django.db.models import F
from django.db.models.lookups import In
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from dj_mint.shape import lookup_detail
from helpers import stock
from testapp.models import Book


@pytest.fixture(autouse=True)
def fresh_memos():
    lazy._forget_lazy_shapes()  # (conftest: first-use admission, so every run fills or hits)


def _run(make):
    with CaptureQueriesContext(connection) as ctx:
        rows = [b.pk for b in make()]
    return rows, [q["sql"] for q in ctx.captured_queries]


def _same_as_stock(make):
    with stock():
        expected = _run(make)
    assert _run(make) == expected


def test_vkey_keeps_the_item_type():
    """[True, False] == [1, 0] and they hash alike; a key on the items alone conflates them."""
    keys = {lazy.keys._param_vkey(v) for v in ([True, False], [1, 0], (1, 0), [1.0, 0.0])}
    assert len(keys) == 4


@pytest.mark.parametrize(
    "first, second",
    [
        ([1, 0], [True, False]),  # CharField: "1","0" vs "True","False"
        ([True, False], [1, 0]),
        (list(range(10)), [float(i) for i in range(10)]),  # "0" vs "0.0"
    ],
)
def test_equal_but_differently_prepared_lists_get_their_own_params(first, second):
    for values in (first, second, first):
        _same_as_stock(lambda v=values: Book.objects.filter(title__in=v).order_by("pk"))


def test_long_mixed_list_dedupes_after_prep():
    """["1", "01", 1] is three raw values but one id: In dedupes after get_prep_value()."""
    ids = ["1", "01", 1, 2, "2", 3, "03", 4, 5, "5", 6]
    for _ in range(2):
        _same_as_stock(lambda: Book.objects.filter(pk__in=ids).order_by("pk"))


def test_plain_detail_matches_the_prepped_detail():
    field = Book._meta.pk
    for values in ([1, 1, 2, 3, 4, 5, 6, 7, 8, 9], ["1", "01", 1, 2, 3, 4, 5, 6, 7, 8]):
        fast = lookup_detail(In, field, values, connection, prepped=False, plain=frozenset({int}))
        slow = lookup_detail(In, field, values, connection, prepped=False)
        assert fast == slow


def test_expression_items_still_leave_the_cache():
    ids = [1, 2, 3, 4, 5, 6, 7, 8, F("pk")]
    for _ in range(2):
        _same_as_stock(lambda: Book.objects.filter(pk__in=ids).order_by("pk"))
