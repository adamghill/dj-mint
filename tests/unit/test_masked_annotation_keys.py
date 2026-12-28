"""Annotations masked out of the SELECT must still be part of the shape key.

`annotate(...).values(...)` subsets and `alias()` keep an annotation in `query.annotations` but out
of `annotation_select`. It emits no SQL of its own, but the joins it resolved hold alias refcounts,
and the compiler's FROM clause skips every alias whose refcount is 0. `values_list("author_id")`
leaves a trimmed, unreferenced author join in alias_map; a masked `Count("author__name")` references
the same join. The key used to sig only the *selected* annotations, so the two queries had equal
keys and the second ran the first one's SQL, LEFT OUTER JOIN included (an unordered read also came
back in a different order). django_orm_bench.py's wide+annotate / wide+annotate-sum pair found it.
"""

import itertools

import pytest
from django.db import connection
from django.db.models import Count, F, Max, Sum
from django.test.utils import CaptureQueriesContext

import dj_mint
from dj_mint import lazy
from dj_mint.cache import SHAPE_CACHE
from helpers import stock
from testapp.models import Author, Book

# Each pair: the same visible columns, different masked annotations. The joined ones reference the
# author join that values("author_id") leaves unreferenced.
MASKED = {
    "count_join": lambda qs: qs.annotate(n=Count("author__name")),
    "sum_local": lambda qs: qs.annotate(s=Sum("pages")),
    "max_join": lambda qs: qs.annotate(m=Max("author__city")),
    "alias_join": lambda qs: qs.alias(x=F("author__name")),
    "alias_local": lambda qs: qs.alias(x=F("pages")),
}
TERMINALS = {
    "values_list": lambda qs: list(qs.values_list("id", "author_id").order_by("pk")),
    "values": lambda qs: list(qs.values("id", "author_id").order_by("pk")),
    "values_unordered": lambda qs: sorted(qs.values_list("id", "author_id"), key=repr),
}


@pytest.fixture(scope="module", autouse=True)
def rows():
    with stock():
        a = Author.objects.create(name="masked-a", city="x")
        made = [
            Book.objects.create(title="masked-1", pages=1, author=a),
            Book.objects.create(title="masked-2", pages=2, author=None),
        ]
    yield
    with stock():
        for b in made:
            b.delete()
        a.delete()


@pytest.fixture(params=[True, False], ids=["lazy", "no-lazy"])
def layer(request):
    """The lazy layer and the plain shape-cache path (install(lazy=False)) both use the shape key."""
    if not request.param:
        dj_mint.uninstall()
        dj_mint.install(lazy=False)
    yield request.param
    if not request.param:
        dj_mint.uninstall()
        dj_mint.install()


def _run(masked, terminal):
    with CaptureQueriesContext(connection) as ctx:
        result = TERMINALS[terminal](MASKED[masked](Book.objects.all()))
    return result, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("terminal", list(TERMINALS))
@pytest.mark.parametrize(("first", "second"), list(itertools.permutations(MASKED, 2)))
def test_second_masked_annotation_gets_its_own_sql(layer, first, second, terminal):
    SHAPE_CACHE.clear()
    lazy._forget_lazy_shapes()
    _run(first, terminal)  # warms the key
    _run(first, terminal)  # served from it
    got = _run(second, terminal)
    with stock():
        expected = _run(second, terminal)
    assert got == expected


def test_masked_annotation_chains_stay_lazy():
    """Keying masked annotations must not make annotated lazy chains fail their first-use
    verification (that would be silent: stock would serve them forever)."""
    SHAPE_CACHE.clear()
    lazy._forget_lazy_shapes()
    for masked, terminal in itertools.product(MASKED, TERMINALS):
        _run(masked, terminal)
        _run(masked, terminal)
    assert not lazy.evaluate._LAZY_LEFT


# count()/exists() run Django's aggregation query, which drops an unused annotation but keeps the join
# it referenced. A related manager's fk filter leaves the same join trimmed at refcount 0. The
# aggregation query's own key (mint_execute_sql's single shape) has no annotation left to tell them
# apart, so it keys the refcounts. The fuzzer found it on Postgres after ~1500 warm chains; minimised:
# author2.books.defer(..).count() then author1.books.annotate(author_name=F("author__name")).count().
SINGLE_FIRST = {
    "defer": lambda m: m.defer("pages", "title"),
    "plain": lambda m: m.all(),
    "filter_pk": lambda m: m.filter(author__id__gte=0),
}
SINGLE_SECOND = {
    "alias_join": lambda m: m.annotate(author_name=F("author__name")),
    "alias_join_masked": lambda m: m.alias(author_name=F("author__name")),
}


def _single(make, author, term):
    with CaptureQueriesContext(connection) as ctx:
        result = getattr(make(author.books), term)()
    return result, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("term", ["count", "exists"])
@pytest.mark.parametrize("second", list(SINGLE_SECOND))
@pytest.mark.parametrize("first", list(SINGLE_FIRST))
def test_aggregation_keeps_the_dropped_annotations_join(layer, first, second, term):
    with stock():
        author = Author.objects.get(name="masked-a")
    SHAPE_CACHE.clear()
    lazy._forget_lazy_shapes()
    _single(SINGLE_FIRST[first], author, term)  # warms the key
    _single(SINGLE_FIRST[first], author, term)  # served from it
    got = _single(SINGLE_SECOND[second], author, term)
    with stock():
        expected = _single(SINGLE_SECOND[second], author, term)
    assert got == expected
