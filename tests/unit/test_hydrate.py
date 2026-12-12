"""Queryset-level hydration: every fast-path result must equal stock Django's."""

from decimal import Decimal

import pytest
from django.db import connection
from django.db.models import Count, DecimalField, F, FilteredRelation, Q, Value
from django.test.utils import CaptureQueriesContext

import dj_mint
from helpers import assert_same_as_stock, state, stock, tree
from testapp.models import Attachment, Author, Book, CustomInit, Profile


def test_plain():
    assert_same_as_stock(lambda: Book.objects.all())


def test_forward_select_related():
    assert_same_as_stock(lambda: Book.objects.select_related("author"), tree)


def test_reverse_one_to_one():
    got = assert_same_as_stock(lambda: Author.objects.select_related("profile"), tree)
    assert len(got) == 2
    alice = Author.objects.select_related("profile").get(name="alice")
    assert alice.profile._state.fields_cache["author"] is alice
    bob = Author.objects.select_related("profile").get(name="bob")
    with pytest.raises(Profile.DoesNotExist):
        _ = bob.profile


def test_nested():
    assert_same_as_stock(lambda: Book.objects.select_related("author__profile"), tree)


def test_filtered_relation():
    def make():
        return (
            Author.objects.annotate(t1=FilteredRelation("books", condition=Q(books__title="t1")))
            .select_related("t1")
            .order_by("pk")
        )

    with stock():
        expected = [(tree(a), tree(getattr(a, "t1", None))) for a in make()]
    got = [(tree(a), tree(getattr(a, "t1", None))) for a in make()]
    assert got == expected
    assert make()[0].t1.title == "t1"


def test_defer_and_only():
    assert_same_as_stock(lambda: Book.objects.only("id", "title"))
    assert_same_as_stock(lambda: Book.objects.defer("doc"))
    b = Book.objects.only("id").first()
    assert b.pages == 0  # lazy load still works


def test_alias_takes_fast_path():
    assert_same_as_stock(lambda: Book.objects.alias(p2=F("pages") * 2).filter(p2__gt=10))


@pytest.mark.parametrize(
    "make",
    [
        lambda: Author.objects.annotate(n=Count("books")),
        lambda: Author.objects.annotate(n=Count("books")).filter(n__gte=0).order_by("pk"),
        lambda: Book.objects.annotate(pp=F("pages") * 2).order_by("pk"),
        lambda: Book.objects.only("id").annotate(n=Count("id")),
        lambda: Book.objects.select_related("author").annotate(n=Count("id")),
    ],
    ids=["count", "count_filtered", "expression", "only", "select_related"],
)
def test_annotations_take_fast_path(make):
    assert_same_as_stock(make)
    a = Author.objects.annotate(n=Count("books")).get(name="alice")
    assert a.n == 150
    assert "n" in a.__dict__


def test_file_field_takes_fast_path():
    assert dj_mint.ineligible_reason(Attachment.objects.all()) is None
    assert_same_as_stock(lambda: Attachment.objects.all())
    assert Attachment.objects.get().file.name == "x/a.txt"


def test_custom_init_falls_back():
    assert dj_mint.ineligible_reason(CustomInit.objects.all()) == "custom __init__"
    assert all(o.custom for o in CustomInit.objects.all())


@pytest.mark.parametrize(
    "iterable, patch",
    [
        (dj_mint.MintModelIterable, "dj_mint.specs.flat_spec"),
        (dj_mint.iterables.HydrateOnlyModelIterable, "dj_mint.iterables.plain_root_columns"),
    ],
    ids=["mint", "hydrate_only"],
)
def test_unexpected_shape_falls_back_before_executing(iterable, patch, monkeypatch):
    with stock():
        expected = [state(b) for b in Book.objects.all()]
    monkeypatch.setattr(patch, lambda *a: None)
    if store := getattr(connection, "_dj_mint_flat_plans", None):
        store.clear()  # force a miss so the patched builder runs
    it = iterable(Book.objects.all())
    with CaptureQueriesContext(connection) as ctx:
        got = [state(b) for b in it]
    assert got == expected
    assert it.last_reason == "unexpected select shape"
    assert len(ctx.captured_queries) == 1  # validated before running, so no re-run


def _flat_plan(qs):
    from dj_mint.execute import compile_query
    from dj_mint.specs import flat_query_plan

    compiler = qs.query.get_compiler("default")
    compile_query(compiler)
    return flat_query_plan(compiler, qs, "default")


def test_flat_plan_cached_by_column_layout():
    """The same column layout reuses the spec+plan; a different layout gets its own."""
    spec1, plan1 = _flat_plan(Book.objects.all())
    spec2, plan2 = _flat_plan(Book.objects.filter(pages__gt=0).order_by("title"))
    assert spec1 is spec2
    assert plan1 is plan2
    spec3, _ = _flat_plan(Book.objects.defer("pages"))
    assert spec3 is not spec1
    assert "pages" not in spec3.attnames


def test_annotation_converters_resolved_per_query():
    """Same layout signature, different annotation expression: the converters
    must come from each query's own expressions, not a cached merged plan."""
    assert_same_as_stock(
        lambda: Book.objects.annotate(
            x=Value(Decimal("1.5"), output_field=DecimalField(max_digits=4, decimal_places=1))
        ),
        lambda b: b.x,
    )
    assert_same_as_stock(lambda: Book.objects.annotate(x=Value(7)), lambda b: b.x)
    for expr in (
        Value(Decimal("1.5"), output_field=DecimalField(max_digits=4, decimal_places=1)),
        Value(7),
    ):
        with stock():
            expected = list(Book.objects.annotate(x=expr).values_list("title", "x"))
        assert list(Book.objects.annotate(x=expr).values_list("title", "x")) == expected


def _tree_plan(qs):
    from dj_mint.execute import compile_query
    from dj_mint.specs import tree_query_plan

    compiler = qs.query.get_compiler("default")
    compile_query(compiler)
    return tree_query_plan(compiler, qs, "default")


def test_tree_plan_cached_and_rechecks_related_models():
    """select_related plans cache by layout, but related models' init-signal
    checks still run on every evaluation."""
    from django.db.models.signals import pre_init

    spec1, _ = _tree_plan(Book.objects.select_related("author"))
    spec2, _ = _tree_plan(Book.objects.select_related("author").filter(pages__gt=0))
    assert spec1 is spec2
    spec3, _ = _tree_plan(Book.objects.select_related("author__profile"))
    assert spec3 is not spec1

    with stock():
        expected = [tree(b) for b in Book.objects.select_related("author").order_by("pk")]

    def listener(**kw):
        return None

    pre_init.connect(listener, sender=Author)
    try:
        it = dj_mint.MintModelIterable(Book.objects.select_related("author").order_by("pk"))
        assert [tree(b) for b in it] == expected
        assert it.last_reason == "related model Author: pre_init/post_init listeners"
    finally:
        pre_init.disconnect(listener, sender=Author)


def test_save_roundtrip():
    b = Book.objects.get(title="t3")
    b.title = "t3-changed"
    b.save()
    assert Book.objects.get(pk=b.pk).title == "t3-changed"
    Book.objects.filter(pk=b.pk).update(title="t3")


def test_iterator():
    assert_same_as_stock(lambda: Book.objects.iterator(chunk_size=7))


@pytest.mark.parametrize(
    "make",
    [
        lambda: list(Book.objects.values()),
        lambda: list(Book.objects.values("title", "doc", "author__name")),
        lambda: list(Book.objects.values_list("doc", "flag")),
        lambda: list(Book.objects.values_list("doc", flat=True)),
    ],
    ids=["values", "values_fields", "values_list", "flat"],
)
def test_values(make):
    with stock():
        expected = make()
    assert make() == expected
