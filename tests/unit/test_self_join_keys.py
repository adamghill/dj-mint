"""count()/exists() keys must carry the join conditions, not only the aliases and columns.

Gadget joins itself three ways: parent (parent_id = T2.id), children (id = T2.parent_id) and refs
(slug = T2.ref_slug). Filtering any of them on T2.slug gives the same where tree, the same alias
names and the same _lookup_joins: only the ON clause differs. The count()/exists() keys (shape-cache
and lazy) sliced the join conditions out of the shape, so the second relation ran the first one's
cached SQL - a wrong count, or a wrong exists(). The fuzzer found it on Postgres (an unlucky pair).
"""

import itertools

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

import dj_mint
from dj_mint import lazy
from dj_mint.cache import SHAPE_CACHE
from fuzz_helpers import create_rows
from helpers import stock
from testapp.models import Gadget

RELATIONS = ["parent", "children", "refs"]
LOOKUPS = [("slug", "g1"), ("slug__isnull", False)]


@pytest.fixture(scope="module", autouse=True)
def rows():
    cleanup = create_rows()
    yield
    cleanup()


@pytest.fixture(params=[True, False], ids=["lazy", "no-lazy"])
def layer(request):
    """The lazy layer and the plain shape-cache path (install(lazy=False)) each key count()/exists()."""
    if not request.param:
        dj_mint.uninstall()
        dj_mint.install(lazy=False)
    yield request.param
    if not request.param:
        dj_mint.uninstall()
        dj_mint.install()


def _run(rel, lookup, value, term):
    with CaptureQueriesContext(connection) as ctx:
        result = getattr(Gadget.objects.filter(**{f"{rel}__{lookup}": value}), term)()
    return result, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("term", ["count", "exists"])
@pytest.mark.parametrize(("lookup", "value"), LOOKUPS)
@pytest.mark.parametrize(("first", "second"), list(itertools.permutations(RELATIONS, 2)))
def test_second_relation_gets_its_own_sql(layer, first, second, lookup, value, term):
    SHAPE_CACHE.clear()
    lazy._forget_lazy_shapes()
    _run(first, lookup, value, term)  # warms the key
    _run(first, lookup, value, term)  # served from it
    got = _run(second, lookup, value, term)
    with stock():
        expected = _run(second, lookup, value, term)
    assert got == expected


@pytest.mark.parametrize("term", ["count", "exists"])
def test_counts_differ_between_relations(term):
    """The data makes the bug visible in the result, not just the SQL text."""
    with stock():
        expected = [_run(rel, "slug__isnull", False, term)[0] for rel in RELATIONS]
    for _ in range(2):  # cold, then warm
        assert [_run(rel, "slug__isnull", False, term)[0] for rel in RELATIONS] == expected
