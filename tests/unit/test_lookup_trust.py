"""Lookups that write different SQL for different values.

A shape's SQL is reused for every value of that shape, so a lookup is only cached when its SQL
is written by Django code dj_mint knows (shape.sql_trust()). A project's own lookup can read its
value in as_sql(); so can GeoDjango's (a geometry in another SRID is wrapped in ST_Transform()).
"""

import pytest
from django.db import connection
from django.db.models import IntegerField, Lookup, Q, Transform
from django.db.models.lookups import Exact, In
from django.test.utils import CaptureQueriesContext, register_lookup

from dj_mint import shape
from helpers import stock
from testapp.models import Book


class ByValue(Lookup):
    """SQL depends on the value itself."""

    lookup_name = "by_value"

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        op = "=" if self.rhs < 3 else ">="
        return f"{lhs} {op} {rhs}", [*lhs_params, *rhs_params]


class ByType(ByValue):
    """SQL depends on the value's type."""

    lookup_name = "by_type"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        op = "=" if isinstance(self.rhs, int) else ">="
        return f"{lhs} {op} %s", [*lhs_params, int(self.rhs)]


class RhsOp(Exact):
    """A Django lookup with one method overridden."""

    lookup_name = "rhs_op"

    def get_rhs_op(self, connection, rhs):
        return f"= {rhs}" if self.rhs < 3 else f">= {rhs}"


class Renamed(In):
    """Only class constants: its SQL is still Django's."""

    lookup_name = "renamed"


LOOKUPS = [ByValue, ByType, RhsOp, Renamed]


@pytest.fixture(autouse=True)
def _registered():
    with register_lookup(IntegerField, *LOOKUPS):
        yield


TERMINALS = {
    "list": lambda qs: [o.pk for o in qs],
    "count": lambda qs: qs.count(),
    "exists": lambda qs: qs.exists(),
}
WRAPS = {"plain": lambda q: q, "negated": lambda q: ~q, "or": lambda q: q | Q(pk=0)}


def outcomes(name, values, wrap=WRAPS["plain"], terminal=TERMINALS["list"]):
    """(result, SQL) of the same filter run for each value in turn."""
    out = []
    for value in values:
        with CaptureQueriesContext(connection) as queries:
            result = terminal(Book.objects.filter(wrap(Q(**{f"pages__{name}": value}))))
        out.append((result, [q["sql"] for q in queries]))
    return out


def check(name, values, **kwargs):
    mint = outcomes(name, values, **kwargs)
    with stock():
        assert mint == outcomes(name, values, **kwargs)


@pytest.mark.parametrize("terminal", TERMINALS)
@pytest.mark.parametrize("wrap", WRAPS)
@pytest.mark.parametrize(
    ("name", "first", "then"),
    [("by_value", 1, 3), ("by_type", 3, "3"), ("rhs_op", 1, 3), ("renamed", [1], [3])],
)
def test_custom_lookups(data, name, first, then, wrap, terminal):
    values = [first, first, first, then, then, first]
    check(name, values, wrap=WRAPS[wrap], terminal=TERMINALS[terminal])


def test_trust():
    assert shape.sql_trust(Exact) is shape.BY_SHAPE
    assert shape.sql_trust(In) is shape.BY_SHAPE
    assert shape.sql_trust(Renamed) is shape.BY_SHAPE
    for lookup in (ByValue, ByType, RhsOp):
        assert shape.sql_trust(lookup) is None


def test_contrib_trust():
    ranges = pytest.importorskip("django.contrib.postgres.fields.ranges")
    assert shape.sql_trust(ranges.DateTimeRangeContains) is shape.BY_VALUE_TYPE


def test_custom_transform_still_cached(data):
    class Plus(Transform):
        lookup_name = "plus"
        template = "(%(expressions)s + 1)"

    with register_lookup(IntegerField, Plus):
        check("plus", [1, 1, 2, 3])
