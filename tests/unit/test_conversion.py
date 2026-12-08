"""conversion_plan(): per-connection caching for plain model-field columns."""

import pytest
from django.db.models import Count, F
from django.test.utils import override_settings

from dj_mint.compiler import compile_query
from dj_mint.conversion import _build_plan, conversion_plan
from helpers import stock, tree
from testapp.models import Author, Book


def plan_for(qs):
    compiler = qs.query.get_compiler(qs.db)
    compile_query(compiler)
    return conversion_plan(compiler)


def test_plain_columns_reuse_the_cached_plan():
    first = plan_for(Book.objects.filter(pk=1))
    assert plan_for(Book.objects.filter(pages__gt=3)) is first
    assert plan_for(Book.objects.select_related("author")) is not first  # different columns


def describe(plan):
    """Comparable form of a plan: ops plus each helper's converter names."""
    return plan.ops, [[c.__qualname__ for c in convs] for convs, _, _ in plan.helpers]


MIXED = {
    "annotate": lambda: Author.objects.annotate(n=Count("books")),
    "select_related_annotate": lambda: Book.objects.select_related("author").annotate(
        p=F("pages") * 2
    ),
    "values_annotate": lambda: Book.objects.annotate(n=Count("id")).values("doc", "flag", "n"),
}


@pytest.mark.parametrize("make", MIXED.values(), ids=MIXED.keys())
def test_mixed_columns_plan_matches_a_full_build(make):
    qs = make()
    compiler = qs.query.get_compiler(qs.db)
    compile_query(compiler)
    fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
    full = _build_plan(compiler, fields, range(len(fields)))
    for _ in range(2):  # cache miss, then hit
        plan = conversion_plan(compiler)
        assert describe(plan) == describe(full)
    # annotation converters are looked up per query, so each gets a fresh plan
    assert plan_for(make()) is not plan_for(make())


def test_setting_change_invalidates_cached_plans():
    first = plan_for(Book.objects.all())
    with override_settings(USE_TZ=False):
        assert plan_for(Book.objects.all()) is not first


def test_cached_plan_output_matches_stock():
    def make():
        return list(Book.objects.select_related("author").annotate(p=F("pages")).order_by("pk"))

    for _ in range(3):  # first run builds and caches, later runs hit the cache
        with stock():
            expected = [tree(b) for b in make()]
        assert [tree(b) for b in make()] == expected
        with stock():
            expected = [tree(b) for b in Book.objects.select_related("author").order_by("pk")]
        assert [tree(b) for b in Book.objects.select_related("author").order_by("pk")] == expected
