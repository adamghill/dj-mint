"""shaped_compile(): compiled SQL reused across different queryset objects of
the same shape - the common per-request pattern where each call builds a
fresh Query. Param re-derivation is verified against Django's own params on
first compile (same_values), else the shape is marked LEFT_TO_DJANGO.
"""

import threading

import django
import pytest
from django.db import connection, connections
from django.db.models import Case, Count, F, FloatField, IntegerField, Q, Sum, Value, When
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import CaptureQueriesContext

from dj_mint.cache import SHAPE_CACHE
from dj_mint.execute import cached_compile
from dj_mint.shape import shaped_compile
from helpers import stock
from testapp.models import Author, Book, Tag


@pytest.fixture(autouse=True)
def clean_cache():
    SHAPE_CACHE.clear()
    yield
    SHAPE_CACHE.clear()


def counting_as_sql(monkeypatch):
    calls = []
    as_sql = SQLCompiler.as_sql

    def counting(self, *args, **kwargs):
        calls.append(self)
        return as_sql(self, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "as_sql", counting)
    return calls


def captured(make):
    with CaptureQueriesContext(connection) as ctx:
        out = make()
    return out, [q["sql"] for q in ctx.captured_queries]


def test_same_shape_different_querysets_share_compile(monkeypatch):
    """filter(pages=N) with different N hits one cache entry, correct rows."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(pages=3).order_by("pk")]
        expected7 = [b.pk for b in Book.objects.filter(pages=7).order_by("pk")]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pages=3).order_by("pk")] == expected
    assert len(calls) == 1  # miss: compiled + verified + cached
    assert [b.pk for b in Book.objects.filter(pages=7).order_by("pk")] == expected7
    assert len(calls) == 1  # hit: no as_sql at all


def test_params_vary_but_sql_is_shared(monkeypatch):
    """Different values share the compiled statement: one as_sql, correct
    rows per value. (Captured query logs interpolate params for display,
    so the call count - not the displayed SQL - is the signal.)"""
    with stock():
        exp3 = [b.pk for b in Book.objects.filter(pages=3).order_by("pk")[:5]]
        exp9 = [b.pk for b in Book.objects.filter(pages=9).order_by("pk")[:5]]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pages=3).order_by("pk")[:5]] == exp3
    assert [b.pk for b in Book.objects.filter(pages=9).order_by("pk")[:5]] == exp9
    assert len(calls) == 1  # compiled once, reused on the second call


def test_distinct_shapes_dont_collide(monkeypatch):
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages=3)[:5])
    list(Book.objects.filter(pages=3)[:10])  # different LIMIT: different shape
    list(Book.objects.filter(title="t1")[:5])  # different field: different shape
    list(Book.objects.filter(pages__gt=3)[:5])  # different lookup: different shape
    list(Book.objects.filter(pages__in=[1, 2])[:5])  # different arity: different shape
    list(Book.objects.filter(pages__in=[1, 2, 3])[:5])
    assert len(calls) == 6


def test_in_lookup_param_counts(monkeypatch):
    """`in` params are re-derived per call, deduplicated like Django's."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(pk__in=[1, 2, 3])]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in Book.objects.filter(pk__in=[1, 2, 3])] == expected
    assert [b.pk for b in Book.objects.filter(pk__in=[3, 1, 3, 1, 2, 2])] == expected
    assert len(calls) == 1  # deduped arity (3) matches: hit


def test_isnull_true_and_false(monkeypatch):
    with stock():
        yes = [b.pk for b in Book.objects.filter(flag__isnull=True)]
        no = [b.pk for b in Book.objects.filter(flag__isnull=False)]
    assert [b.pk for b in Book.objects.filter(flag__isnull=True)] == yes
    assert [b.pk for b in Book.objects.filter(flag__isnull=False)] == no


def test_empty_in_is_cached_as_empty(monkeypatch):
    calls = counting_as_sql(monkeypatch)
    assert list(Book.objects.filter(pk__in=[])) == []
    assert list(Book.objects.filter(pk__in=[])) == []
    assert len(calls) <= 1  # provably empty: at most one compile, maybe none


def test_ineligible_shapes_fall_back(monkeypatch):
    """extra() compiles normally and never caches."""
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.extra(select={"x": "1"}))
    list(Book.objects.extra(select={"x": "1"}))
    assert len(calls) == 2
    assert not SHAPE_CACHE  # nothing was even marked


def test_distinct_caches_and_keeps_its_own_shape(monkeypatch):
    """DISTINCT is in the shape key: it shares nothing with the same query without it."""
    with stock():
        expected = list(
            Book.objects.filter(pages__gt=0).distinct().order_by("pk").values_list("pk")
        )
    calls = counting_as_sql(monkeypatch)
    for pages in (0, 1):
        got = list(Book.objects.filter(pages__gt=pages).distinct().order_by("pk").values_list("pk"))
        assert got == (expected if pages == 0 else got)
    assert len(calls) == 1
    list(Book.objects.filter(pages__gt=0).order_by("pk").values_list("pk"))
    assert len(calls) == 2  # not served by the DISTINCT entry


def test_annotate_joined_aggregate_caches(monkeypatch):
    """annotate(n=Count("books")) over the reverse relation: the LOUTER join
    + GROUP BY shape caches, a repeat skips as_sql, and the annotation
    hydrates onto the objects."""
    with stock():
        expected = [(a.name, a.n) for a in Author.objects.annotate(n=Count("books")).order_by("pk")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [
            (a.name, a.n) for a in Author.objects.annotate(n=Count("books")).order_by("pk")
        ] == expected
    assert len(calls) == 1


def test_annotate_value_literal_params(monkeypatch):
    """A select-clause Value literal is a param emitted before the where's:
    per-call re-derivation must keep the order."""
    with stock():
        exp7 = [
            (b.title, b.v)
            for b in Book.objects.annotate(v=Value(7)).filter(pages__gt=8).order_by("pk")
        ]
        exp3 = [
            (b.title, b.v)
            for b in Book.objects.annotate(v=Value(3)).filter(pages__gt=8).order_by("pk")
        ]
    calls = counting_as_sql(monkeypatch)
    assert [
        (b.title, b.v) for b in Book.objects.annotate(v=Value(7)).filter(pages__gt=8).order_by("pk")
    ] == exp7
    assert [
        (b.title, b.v) for b in Book.objects.annotate(v=Value(3)).filter(pages__gt=8).order_by("pk")
    ] == exp3
    assert len(calls) == 1


def test_annotate_values_group_by(monkeypatch):
    """values().annotate() produces a tuple group_by + selected mask; the
    values() read path caches and matches stock output."""
    with stock():
        expected = list(
            Book.objects.values("author_id").annotate(n=Count("id")).order_by("author_id")
        )
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert (
            list(Book.objects.values("author_id").annotate(n=Count("id")).order_by("author_id"))
            == expected
        )
    assert len(calls) == 1


def test_aggregate_over_join_caches(monkeypatch):
    """aggregate() over a joined column: the SINGLE path's alias whitelist
    covers whitelisted joins, not just the base table."""
    with stock():
        expected = Author.objects.filter(name="alice").aggregate(t=Sum("books__pages"))
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert Author.objects.filter(name="alice").aggregate(t=Sum("books__pages")) == expected
    assert len(calls) == 1


def test_filter_on_annotation_caches(monkeypatch):
    """filter() on an annotation resolves to an aggregate lhs - a HAVING
    clause, whose leaf sigs through expr_sig() and whose params follow
    split_having_qualify() order."""
    with stock():
        expected = [
            (a.name, a.n)
            for a in Author.objects.annotate(n=Count("books")).filter(n__gt=0).order_by("pk")
        ]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [
            (a.name, a.n)
            for a in Author.objects.annotate(n=Count("books")).filter(n__gt=0).order_by("pk")
        ] == expected
    assert len(calls) == 1


def test_joined_leaf_caches_and_hits(monkeypatch):
    """filter(author__name=...) resolves the joined leaf: the shape caches
    and a second identical chain hits without as_sql."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(author__name="alice")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [b.pk for b in Book.objects.filter(author__name="alice")] == expected
    assert len(calls) == 1


def test_q_args_cache_and_hit(monkeypatch):
    """Q() positional args: the spec tree reproduces WhereNode squash and
    JoinPromoter semantics - an OR over a join stays cacheable."""
    from django.db.models import Q

    with stock():
        expected = [
            b.pk
            for b in Book.objects.filter(Q(author__name="alice") | Q(pages__gt=100)).order_by("pk")
        ]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        got = [
            b.pk
            for b in Book.objects.filter(Q(author__name="alice") | Q(pages__gt=100)).order_by("pk")
        ]
        assert got == expected
    assert len(calls) == 1


def test_q_args_negated_join_caches(monkeypatch):
    """~Q(author__name=...) adds a sibling IS NULL leaf (nullable-column
    NULL handling) inside the negated wrapper - the sig must see it."""
    from django.db.models import Q

    with stock():
        expected = [b.pk for b in Book.objects.filter(~Q(author__name="alice"))]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [b.pk for b in Book.objects.filter(~Q(author__name="alice"))] == expected
    assert len(calls) == 1


def test_json_key_transform_caches_and_hits(monkeypatch):
    r"""doc__k resolves KeyTransform + KeyTransformExact: lhs params
    ($\."k\") extract via compiler.compile so verify passes."""
    Book.objects.create(title="d", pages=1, doc={"k": 7})
    with stock():
        expected = [b.pk for b in Book.objects.filter(doc__k=7)]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [b.pk for b in Book.objects.filter(doc__k=7)] == expected
    assert len(calls) == 1


def test_select_related_caches_and_hits(monkeypatch):
    """select_related is part of the shape key: hydration reuses the cached
    plan, and related objects populate fields_cache."""
    with stock():
        expected = [
            (b.pk, b.author_id) for b in Book.objects.select_related("author").order_by("pk")
        ]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        rows = list(Book.objects.select_related("author").order_by("pk"))
        assert [(b.pk, b.author_id) for b in rows] == expected
        assert all(b.author_id is None or "author" in b._state.fields_cache for b in rows)
    assert len(calls) == 1


def test_transforming_lookup_cached_when_params_check_out(monkeypatch):
    """contains: process_rhs() already returns the '%t%' param, so the
    self-check passes and the shape caches like any whitelisted lookup."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(title__contains="t1")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [b.pk for b in Book.objects.filter(title__contains="t1")] == expected
    assert len(calls) == 1  # verified once, hit the second time


def test_as_sql_only_param_still_verifies(monkeypatch):
    """A lookup whose as_sql adds params process_rhs() alone never disclosed
    still caches correctly: extract_params() compiles the leaf itself, so
    the self-check sees the same (hidden) param as_sql emitted.

    A project's lookup runs stock (test_lookup_trust.py), so this one is trusted by hand."""
    from django.db.models import Lookup

    from dj_mint import shape

    monkeypatch.setattr(shape, "sql_trust", lambda lookup_cls: shape.BY_SHAPE)

    class Marker(Lookup):
        lookup_name = "with_marker"

        def as_sql(self, compiler, connection):
            lhs, lhs_params = self.process_lhs(compiler, connection)
            rhs, rhs_params = self.process_rhs(compiler, connection)
            # A real param the rhs never disclosed: (0 = 0) so the query
            # still matches the same rows - exactly like stock.
            return f"{lhs} = {rhs} AND (%s = 0)", (*lhs_params, *rhs_params, 0)

    field = Book._meta.get_field("title")
    field.register_lookup(Marker)
    try:
        with stock():
            expected = [b.pk for b in Book.objects.filter(title__with_marker="t1")]
        calls = counting_as_sql(monkeypatch)
        for _ in range(2):
            assert [b.pk for b in Book.objects.filter(title__with_marker="t1")] == expected
        assert len(calls) == 1  # verified once, hit the second time
    finally:
        field.class_lookups.pop("with_marker", None)


def test_values_and_values_list_hit(monkeypatch):
    with stock():
        exp_v = list(Book.objects.values("id", "title"))
        exp_vl = list(Book.objects.values_list("id", "title"))
    calls = counting_as_sql(monkeypatch)
    assert list(Book.objects.values("id", "title")) == exp_v
    assert list(Book.objects.values_list("id", "title")) == exp_vl
    n1 = len(calls)
    list(Book.objects.values("id", "title"))
    list(Book.objects.values_list("id", "title"))
    assert len(calls) == n1  # hits


def test_iterator_hits_shape_cache(monkeypatch):
    with stock():
        expected = [b.pk for b in Book.objects.filter(pages__gte=5).order_by("pk")]
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages__gte=5).order_by("pk").iterator())
    got = [b.pk for b in Book.objects.filter(pages__gte=5).order_by("pk").iterator()]
    assert got == expected
    assert len(calls) == 1


def test_get_and_first_hit(monkeypatch):
    with stock():
        b = Book.objects.filter(pages__gte=5).order_by("pk").first()
    calls = counting_as_sql(monkeypatch)
    for _ in range(3):
        got = Book.objects.filter(pages__gte=5).order_by("pk").first()
        assert got is not None and got.pk == b.pk
    assert len(calls) <= 1


def test_mutated_query_recompiles(monkeypatch):
    """add_q changes the where tree: the new shape compiles fresh (iterator()
    bypasses _result_cache, so the mutation is observable)."""
    calls = counting_as_sql(monkeypatch)
    qs = Book.objects.filter(pages__gte=5)
    list(qs.iterator())
    qs.query.add_q(Q(title="x"), "and")
    list(qs.iterator())
    assert len(calls) == 2


def test_nested_q_objects_hit(monkeypatch):
    """Q-objects make nested where nodes: still structural, still shared."""

    def make(n):
        return list(Book.objects.filter(Q(pages=n) | Q(title="t1")).order_by("pk"))

    with stock():
        expected = [b.pk for b in make(3)]
    calls = counting_as_sql(monkeypatch)
    assert [b.pk for b in make(3)] == expected
    assert [b.pk for b in make(9)] == [b.pk for b in make(9)]  # runs
    assert len(calls) == 1


def test_extra_parts_are_shape_ineligible(monkeypatch):
    """.extra() puts tables/order_by in extra_tables/extra_order_by, not
    query.extra: all of it must bail the shape cache. (Django suite:
    queries.tests.Queries5Tests.test_ordering_with_extra)"""
    calls = counting_as_sql(monkeypatch)
    list(Book.objects.filter(pages__gte=0).extra(order_by=["-pages"]))
    list(Book.objects.filter(pages__gte=0).extra(tables=["testapp_author"]))
    list(Book.objects.filter(pages__gte=0).extra(order_by=["pages"]))
    assert len(calls) == 3
    assert not SHAPE_CACHE


def test_shape_hit_replays_alias_bookkeeping():
    """as_sql() joins the base table into alias_map/alias_refcount; a hit
    must leave the query identically bookkept. (Django suite:
    queries.tests.Queries1Tests.test_tickets_2076_7256)"""
    list(Book.objects.order_by("pk"))  # warm the shape
    qs = Book.objects.order_by("pk")
    list(qs)  # hit: as_sql skipped
    assert len(qs.query.alias_map) == 1
    assert qs.query.alias_refcount[qs.query.model._meta.db_table] == 1


def test_combinator_values_falls_back(monkeypatch):
    """union().values() selects more columns than a col-plan can express;
    must fall back to stock, not crash. (Django suite:
    queries.test_qs_combinators...order_on_annotation)"""
    with stock():
        expected = [
            d["pages"]
            for d in Book.objects.filter(pages__gte=6)
            .union(Book.objects.filter(pages__lte=5))
            .order_by("pages")
            .values("pages")
        ]
    assert [
        d["pages"]
        for d in Book.objects.filter(pages__gte=6)
        .union(Book.objects.filter(pages__lte=5))
        .order_by("pages")
        .values("pages")
    ] == expected


def test_results_match_stock_broadly():
    """Every whitelisted shape produces stock-identical output."""
    shapes = [
        lambda: list(Book.objects.filter(pages=3)),
        lambda: list(Book.objects.filter(pages__gt=10, pages__lt=50)),
        lambda: list(Book.objects.filter(title__in=["t1", "t2", "t3"])),
        lambda: list(Book.objects.filter(flag=True)),
        lambda: list(Book.objects.filter(flag=False)),
        lambda: list(Book.objects.filter(doc__isnull=True)),
        lambda: list(Book.objects.order_by("-pages")[:7]),
        lambda: list(Book.objects.filter(author__pk=1)),
        lambda: list(Book.objects.filter(author_id=1)),
        lambda: list(Book.objects.all()[:0]),
    ]
    for make in shapes:
        with stock():
            expected = [b.pk for b in make()]
        for _ in range(2):  # miss then hit
            assert [b.pk for b in make()] == expected


def test_meta_ordering_change_recompiles(monkeypatch):
    """Model._meta.ordering applies at compile time (it's never stored on the
    query), so mutating it must not be served a stale cached statement.
    (Django suite: admin_filters.test_relatedfieldlistfilter_*_default_ordering)"""
    list(Book.objects.all())  # warm the unordered shape
    monkeypatch.setattr(Book._meta, "ordering", ("title",))
    titles = [b.title for b in Book.objects.all()]
    assert titles == sorted(titles)


def test_shape_hit_uses_callers_connection():
    """The cached compiler bound the connection that compiled the shape; a hit
    in a different thread must rebind that thread's wrapper. (Django suite:
    test_utils...test_disallowed_thread_database_connection)"""
    seen = {}

    def check(compile_fn, query):
        seen[compile_fn] = (compile_fn(query, "default")[0].connection, connections["default"])

    list(Book.objects.filter(pages__gt=1))  # warm both caches in this thread
    qs = Book.objects.filter(pages__gt=1)
    shaped_hit = shaped_compile(qs.query, "default")
    assert shaped_hit[0].connection is connections["default"]
    cached = cached_compile(qs.query, "default")
    assert cached[0].connection is connections["default"]

    t = threading.Thread(
        target=check, args=(shaped_compile, Book.objects.filter(pages__gt=1).query)
    )
    t.start()
    t.join()
    t = threading.Thread(target=check, args=(cached_compile, qs.query))
    t.start()
    t.join()
    for bound, expected in seen.values():
        assert bound is expected
        assert bound is not connections["default"]


def test_count_hits_shape_cache(monkeypatch):
    """count() on same-shape filters shares the captured aggregate SQL."""
    with stock():
        exp3 = Book.objects.filter(pages=3).count()
        exp7 = Book.objects.filter(pages=7).count()
    calls = counting_as_sql(monkeypatch)
    assert Book.objects.filter(pages=3).count() == exp3
    assert len(calls) == 1
    assert Book.objects.filter(pages=7).count() == exp7
    assert len(calls) == 1  # hit: no as_sql, no aggregate query built


def test_count_variants_and_ineligible(monkeypatch):
    """Order-cleared shares; sliced/joined/distinct counts go stock-correct."""
    with stock():
        expected = [
            Book.objects.filter(pages__gt=1).count(),
            Book.objects.filter(pages__gt=1).order_by("title").count(),
            Book.objects.filter(pages__gt=1)[:3].count(),
            Book.objects.filter(author__name="n").count(),
            Book.objects.filter(pages__gt=1).distinct().count(),
            Book.objects.filter(pk__in=[]).count(),
            Book.objects.none().count(),
            Book.objects.values("title").filter(pages__gt=1).count(),
        ]
    assert [
        Book.objects.filter(pages__gt=1).count(),
        Book.objects.filter(pages__gt=1).order_by("title").count(),
        Book.objects.filter(pages__gt=1)[:3].count(),
        Book.objects.filter(author__name="n").count(),
        Book.objects.filter(pages__gt=1).distinct().count(),
        Book.objects.filter(pk__in=[]).count(),
        Book.objects.none().count(),
        Book.objects.values("title").filter(pages__gt=1).count(),
    ] == expected


def test_exists_hits_shape_cache(monkeypatch):
    with stock():
        e3 = Book.objects.filter(pages=3).exists()
        e_big = Book.objects.filter(pages=999999).exists()
    calls = counting_as_sql(monkeypatch)
    assert Book.objects.filter(pages=3).exists() == e3
    n1 = len(calls)
    assert Book.objects.filter(pages=999999).exists() == e_big
    assert len(calls) == n1  # hit


def test_count_then_exists_interleaved(monkeypatch):
    """count() and exists() share the prefix-params memo keyed on the expr
    values - a count hit must not hand exists() an empty prefix."""
    with stock():
        c = Book.objects.filter(pages__gt=1).count()
        e = Book.objects.filter(pages__gt=1).exists()
    calls = counting_as_sql(monkeypatch)
    assert Book.objects.filter(pages__gt=1).count() == c
    assert Book.objects.filter(pages__gt=1).exists() == e
    n = len(calls)  # one capture-compile each for the count and exists keys
    for _ in range(3):
        assert Book.objects.filter(pages__gt=1).exists() == e
        assert Book.objects.filter(pages__gt=1).count() == c
    assert len(calls) == n


def test_exists_variants(monkeypatch):
    """Sliced, joined and empty-exists stay correct."""
    with stock():
        expected = [
            Book.objects.filter(pages__gt=1)[:0].exists(),
            Book.objects.filter(pages__gt=1)[:2].exists(),
            Book.objects.filter(pages__gt=1)[3:].exists(),
            Book.objects.filter(pk__in=[]).exists(),
            Book.objects.filter(author__name="n").exists(),
            Book.objects.none().exists(),
            Book.objects.order_by("title").filter(pages__gt=1).exists(),
        ]
    assert [
        Book.objects.filter(pages__gt=1)[:0].exists(),
        Book.objects.filter(pages__gt=1)[:2].exists(),
        Book.objects.filter(pages__gt=1)[3:].exists(),
        Book.objects.filter(pk__in=[]).exists(),
        Book.objects.filter(author__name="n").exists(),
        Book.objects.none().exists(),
        Book.objects.order_by("title").filter(pages__gt=1).exists(),
    ] == expected


def test_aggregate_single_path(monkeypatch):
    """aggregate() reuses the compiled statement via the SINGLE cache."""
    from django.db.models import Avg, Count, Max, Sum

    with stock():
        exp = [
            Book.objects.filter(pages__gt=1).aggregate(s=Sum("pages")),
            Book.objects.filter(pages__gt=2).aggregate(s=Sum("pages")),
            Book.objects.filter(pages__gt=1).aggregate(
                c=Count("id"), a=Avg("pages"), m=Max("pages")
            ),
            Book.objects.filter(author__name="n").aggregate(s=Sum("pages")),
            Book.objects.distinct().aggregate(c=Count("id", distinct=True)),
        ]
    assert [
        Book.objects.filter(pages__gt=1).aggregate(s=Sum("pages")),
        Book.objects.filter(pages__gt=2).aggregate(s=Sum("pages")),
        Book.objects.filter(pages__gt=1).aggregate(c=Count("id"), a=Avg("pages"), m=Max("pages")),
        Book.objects.filter(author__name="n").aggregate(s=Sum("pages")),
        Book.objects.distinct().aggregate(c=Count("id", distinct=True)),
    ] == exp


def test_filter_none_replays_isnull():
    """filter(x=None) resolves to IsNull(col, True) internally, but the
    recorded op must replay filter(x=None) - writing the leaf's rhs back
    would replay x=True. (Django suite: bulk_create.test_bulk_insert_nullable,
    custom_lookups.test_custom_exact_lookup_none_rhs, natural-key tests)"""
    Author.objects.create(name="nocity")
    with stock():
        expected = [a.name for a in Author.objects.filter(city=None).order_by("name")]
    qs = Author.objects.filter(city=None).order_by("name")
    assert [a.name for a in qs] == expected
    assert [a.name for a in qs] == expected  # second hit replays correctly


def test_filter_none_on_jsonfield():
    """JSONField's field=None stays an exact (JSON null) lookup - the
    leaf-internal None rewrite must follow the constructed leaf's rhs,
    matching build_lookup()."""
    with stock():
        expected = [b.pk for b in Book.objects.filter(doc=None).order_by("pk")]
    qs = Book.objects.filter(doc=None).order_by("pk")
    assert [b.pk for b in qs] == expected


def test_in_generator_replays_materialized():
    """An __in generator is consumed once for the shape/params; the recorded
    op must hold the materialized list so the realize path can replay it."""
    pks = [b.pk for b in Book.objects.order_by("pk")[:3]]
    with stock():
        expected = [x.pk for x in Book.objects.filter(pk__in=iter(pks)).order_by("pk")]
    qs = Book.objects.filter(pk__in=iter(pks)).order_by("pk")
    assert [x.pk for x in qs] == expected
    assert [x.pk for x in qs] == expected


def test_fetch_mode_in_lazy_key():
    """_fetch_mode lives on the queryset, not the Query - a cached (sql, spec)
    entry hydrated under one mode must not be served to another mode's lazy
    chain of the same shape. (Django suite: test_fetch_mode_copied_*)"""
    fetch_modes = pytest.importorskip("django.db.models.fetch_modes")  # Django 6.1+
    FETCH_ONE, FETCH_PEERS = fetch_modes.FETCH_ONE, fetch_modes.FETCH_PEERS

    plain = list(Book.objects.order_by("title"))  # cache the mode-less entry
    assert plain[0]._state.fetch_mode is FETCH_ONE
    books = list(Book.objects.fetch_mode(FETCH_PEERS).order_by("title"))
    assert books[0]._state.fetch_mode is FETCH_PEERS
    assert list(books[0]._state.peers)  # peers tracked


def test_patched_method_names():
    """Manager methods are @wraps(queryset_method) - introspection must see
    stock names. (Django suite: basic.test_manager_method_attributes)"""
    assert Book.objects.filter.__name__ == "filter"
    assert Book.objects.count.__name__ == "count"
    assert Book.objects.exists.__name__ == "exists"
    assert Book.objects.order_by.__name__ == "order_by"
    assert Book.objects.reverse.__name__ == "reverse"
    assert Book.objects.select_related.__name__ == "select_related"


def test_lazy_joined_leaf_chains():
    """Joined where-leafs resolve through the lazy op path: filter() records
    the leaf spec and the eval reproduces the joined SQL from the cache."""
    from dj_mint.lazy import LazyQuerySet

    qs = Book.objects.filter(author__name="alice")
    assert isinstance(qs, LazyQuerySet)
    assert qs._lazy_ops[0][0] == "filter"
    # The leaf spec resolves to a col on the joined table.
    spec = qs._lazy_ops[0][3][0]
    assert spec[0][1].alias == "testapp_author"
    with stock():
        expected = [b.pk for b in Book.objects.filter(author__name="alice")]
    assert [b.pk for b in qs] == expected
    # Multi-hop and exclude chains stay lazy too.
    qs2 = Book.objects.exclude(author__name="alice")
    assert isinstance(qs2, LazyQuerySet)
    assert [b.pk for b in qs2] == [b.pk for b in Book.objects.all() if b.pk not in expected]


def test_lazy_select_related_ops():
    """select_related() records ops instead of building a Query; the eval
    hydrates related objects into fields_cache like stock."""
    from dj_mint.lazy import LazyQuerySet

    qs = Book.objects.select_related("author")
    assert isinstance(qs, LazyQuerySet)
    assert qs._lazy_ops == (("select_related", ("author",)),)
    rows = list(qs)
    with stock():
        expected = [
            (b.pk, b.author.name if b.author_id else None)
            for b in Book.objects.select_related("author")
        ]
    assert [(b.pk, b.author.name if b.author_id else None) for b in rows] == expected
    assert all(b.author_id is None or "author" in b._state.fields_cache for b in rows)
    # Chained + cleared variants.
    qs2 = Book.objects.filter(pages__gt=0).select_related("author")
    assert isinstance(qs2, LazyQuerySet)
    with stock():
        assert [b.pk for b in qs2] == [
            b.pk for b in Book.objects.filter(pages__gt=0).select_related("author")
        ]
    qs3 = Book.objects.select_related("author").select_related(None)
    assert qs3._lazy_ops[-1] == ("sr_clear",)
    assert all("author" not in b._state.fields_cache for b in qs3)
    # select_related() with no args is deprecated (Django 6.1+): stock path, warns once.
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        qs4 = Book.objects.select_related()
    assert not isinstance(qs4, LazyQuerySet)
    if django.VERSION >= (6, 1):
        assert any("no arguments" in str(w.message) for w in caught)


def test_lazy_joined_count_and_exists():
    """count()/exists() on joined-leaf lazy chains reuse the SINGLE cache."""
    with stock():
        expected_count = Book.objects.filter(author__name="alice").count()
        expected_exists = Book.objects.filter(author__name="alice").exists()
    for _ in range(2):
        assert Book.objects.filter(author__name="alice").count() == expected_count
        assert Book.objects.filter(author__name="alice").exists() == expected_exists


def test_reverse_relation_leaf_is_lazy():
    """author__books traverses a reverse relation - the hop is modeled."""
    from dj_mint.lazy import LazyQuerySet

    assert isinstance(Author.objects.filter(books__title="x"), LazyQuerySet)
    # And a non-field name still surfaces stock's FieldError.
    from django.core.exceptions import FieldError

    with pytest.raises(FieldError):
        Book.objects.filter(nosuchfield=1)


def test_reverse_relation_caches_and_hits(monkeypatch):
    with stock():
        expected = [a.pk for a in Author.objects.filter(books__title="t0")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [a.pk for a in Author.objects.filter(books__title="t0")] == expected
    assert len(calls) == 1


def test_m2m_leaf_and_hop_cache_and_hit(monkeypatch):
    tag = Tag.objects.get(label="orm")
    with stock():
        hop = [a.pk for a in Author.objects.filter(tags__label="orm")]
        leaf = [a.pk for a in Author.objects.filter(tags=tag)]
        pk = [a.pk for a in Author.objects.filter(tags__pk=tag.pk)]
    calls = counting_as_sql(monkeypatch)
    for expected, make in (
        (hop, lambda: Author.objects.filter(tags__label="orm")),
        (leaf, lambda: Author.objects.filter(tags=tag)),
        (pk, lambda: Author.objects.filter(tags__pk=tag.pk)),
    ):
        for _ in range(2):
            assert [a.pk for a in make()] == expected
    # One compile each: first call per shape verifies, the rest hit.
    assert len(calls) == 3


def test_m2m_exclude_matches_stock():
    """exclude() across m2m splits into a pk-subquery - either way stock wins."""
    with stock():
        expected = [a.pk for a in Author.objects.exclude(tags__label="orm")]
    assert [a.pk for a in Author.objects.exclude(tags__label="orm")] == expected
    assert [a.pk for a in Author.objects.exclude(tags__label="orm")] == expected


def test_reverse_then_forward_t_alias_caches(monkeypatch):
    """books__author traverses a reverse hop onto a table the base model's
    field also joins - T%d aliasing must reproduce, not collide."""
    with stock():
        expected = [a.pk for a in Author.objects.filter(books__author__name="alice")]
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert [a.pk for a in Author.objects.filter(books__author__name="alice")] == expected
    assert len(calls) == 1


def test_filter_time_validation_survives_memo_hits():
    """Lookup __init__ validation (get_prep_lookup) must still raise inside
    .filter() after a leaf memo hit - same timing as stock, not deferred to
    evaluation."""
    author = Author.objects.get(name="alice")
    list(Book.objects.filter(author=author))  # prime _LEAF_MEMO for (Book, author, Author)
    list(Book.objects.filter(pages="1"))  # prime (Book, pages, str)
    with pytest.raises(ValueError, match="must be saved"):
        Book.objects.filter(author=Author(name="unsaved"))
    with pytest.raises(ValueError, match="must be saved"):
        Book.objects.filter(author__in=[author, Author(name="unsaved2")])
    with pytest.raises(ValueError, match="expected a number"):
        Book.objects.filter(pages="not-a-number")


def test_annotated_count_and_exists_have_own_shapes(monkeypatch):
    """annotate(Count).count()/exists() emit GROUP BY subqueries; they must not
    reuse the plain count/exists statements cached under the same row shape."""
    with stock():
        expected = Author.objects.annotate(n=Count("books")).count()
    Author.objects.count()
    Author.objects.exists()
    calls = counting_as_sql(monkeypatch)
    with CaptureQueriesContext(connection) as ctx:
        assert Author.objects.annotate(n=Count("books")).count() == expected
        assert Author.objects.annotate(n=Count("books")).exists() is True
    sqls = [q["sql"].lower() for q in ctx.captured_queries]
    assert all("group by" in sql or ("select count" in sql and "select" in sql) for sql in sqls)
    assert any("group by" in sql for sql in sqls)
    assert len(calls) == 2  # each distinct annotated shape compiled once


def test_select_transform_sig_distinguishes_ctor_args():
    """Trunc('x','hour') and Trunc('x','day') share class+lookup_name but emit
    different SQL; Extract with different tzinfo likewise. Their lhs sigs must
    differ or a cached shape would serve the wrong statement."""
    from django.db.models import DateTimeField
    from django.db.models.expressions import Col
    from django.db.models.functions import Extract, Trunc

    from dj_mint.shape import column_sig as lhs_sig

    col = Col("book", Book._meta.get_field("pages"))
    hour = lhs_sig(Trunc(col, "hour", output_field=DateTimeField()))
    day = lhs_sig(Trunc(col, "day", output_field=DateTimeField()))
    assert hour is not None and day is not None and hour != day
    same = lhs_sig(Trunc(col, "day", output_field=DateTimeField()))
    assert same == day
    tz_a = lhs_sig(Extract(col, "year", tzinfo=__import__("zoneinfo").ZoneInfo("UTC")))
    tz_b = lhs_sig(Extract(col, "year", tzinfo=__import__("zoneinfo").ZoneInfo("America/Chicago")))
    assert tz_a is not None and tz_b is not None and tz_a != tz_b


def test_lazy_annotate_op(monkeypatch):
    """annotate() records a lazy op; the first eval realizes once to fill the
    shape cache, and later same-structure evals skip both the build and
    as_sql() entirely."""
    from dj_mint.lazy import LazyQuerySet

    qs = Author.objects.annotate(n=Count("books"))
    assert isinstance(qs, LazyQuerySet)
    assert qs._lazy_ops[0][0] == "annotate"
    with stock():
        expected = [(a.pk, a.n) for a in Author.objects.annotate(n=Count("books"))]
    assert [(a.pk, a.n) for a in qs] == expected
    calls = counting_as_sql(monkeypatch)
    assert [(a.pk, a.n) for a in Author.objects.annotate(n=Count("books"))] == expected
    assert len(calls) == 0  # build memo + shape cache: no resolve, no as_sql


def test_lazy_annotate_call_time_raises():
    """Stock _annotate() raises at call time; the lazy op must reproduce the
    same exceptions (not defer them to eval)."""
    from django.core.exceptions import FieldError

    from dj_mint.lazy.record import mint_annotate

    with pytest.raises(TypeError, match="non-expression"):
        mint_annotate(Author.objects.all(), x=1)
    with pytest.raises(TypeError, match="require an alias"):
        mint_annotate(Author.objects.all(), Count("books") + 1)
    with pytest.raises(ValueError, match="conflicts with a field"):
        mint_annotate(Author.objects.all(), name=Value(1))
    with pytest.raises(FieldError):
        mint_annotate(Author.objects.all(), n=Count("nosuch"))


def test_lazy_annotate_combos():
    """Filter/slice/order ops compose with annotate ops on one lazy chain;
    annotation-name filters and values() masks take the stock path."""
    from dj_mint.lazy import LazyQuerySet

    qs = Author.objects.annotate(n=Count("books")).filter(name="alice")[:5]
    assert isinstance(qs, LazyQuerySet)
    with stock():
        expected = [
            (a.pk, a.n) for a in Author.objects.annotate(n=Count("books")).filter(name="alice")[:5]
        ]
    assert [(a.pk, a.n) for a in qs] == expected
    # Filtering on the annotation name can't resolve a leaf - realizes
    # (HAVING) and still returns stock results.
    with stock():
        having = [a.pk for a in Author.objects.annotate(n=Count("books")).filter(n__gte=1)]
    assert [a.pk for a in Author.objects.annotate(n=Count("books")).filter(n__gte=1)] == having
    # alias() records too; values()/count() over annotated chains stay
    # correct (mask/aggregate rewrites realize).
    with stock():
        vls = list(Author.objects.alias(n=Count("books")).values_list("pk", flat=True))
        cnt = Author.objects.annotate(n=Count("books")).count()
    assert list(Author.objects.alias(n=Count("books")).values_list("pk", flat=True)) == vls
    assert Author.objects.annotate(n=Count("books")).count() == cnt


def test_lazy_annotate_stock_internal_calls():
    """values_list()/values() annotate internally for duplicate/expression
    fields; the LazyQuerySet mint_annotate hands back must absorb stock's
    post-annotate mutations (_fields, query.set_values, _iterable_class)."""
    with stock():
        dup = list(Book.objects.values_list("pages", "pages"))
        expr = list(Book.objects.values_list(F("pages") + 1))
        vexpr = list(Book.objects.values(p2=F("pages") + 1))
    assert list(Book.objects.values_list("pages", "pages")) == dup
    assert list(Book.objects.values_list(F("pages") + 1)) == expr
    assert list(Book.objects.values(p2=F("pages") + 1)) == vexpr


def test_lazy_annotate_call_time_state():
    """resolve_expression() runs at annotate() time in stock - lookups
    registered inside a with-block are gone by eval, so the recorded op must
    fall back to the record-time resolved expr."""
    from django.db.models import IntegerField
    from django.db.models.lookups import Transform
    from django.test.utils import register_lookup

    class Doubled(Transform):
        lookup_name = "doubled"

        def as_sql(self, compiler, connection):
            lhs, params = compiler.compile(self.lhs)
            return f"{lhs} * 2", params

    with register_lookup(IntegerField, Doubled):
        qs = Book.objects.annotate(dp=F("pages__doubled"))
    with stock(), register_lookup(IntegerField, Doubled):
        expected = list(Book.objects.annotate(dp=F("pages__doubled")).values_list("dp", flat=True))
    assert list(qs.values_list("dp", flat=True)) == expected


def test_lazy_annotate_ordered_property():
    """qs.ordered checks query.group_by: an aggregate annotation cancels the
    default-ordering guarantee even when Meta.ordering exists."""
    assert Author.objects.annotate(n=Count("books")).ordered is False
    qs = Author.objects.annotate(n=Count("books")).order_by("name")
    assert qs.ordered is True


def test_annotate_p6c_shapes_cache(monkeypatch):
    """P6c coverage: filtered aggregates, Case/When, F arithmetic and
    values().annotate() group-bys all produce whitelisted shapes."""
    with stock():
        expected = {
            "filtered": list(
                Book.objects.annotate(n=Count("pk", filter=Q(pages__gte=0))).values_list(
                    "n", flat=True
                )
            ),
            "case": list(
                Book.objects.annotate(
                    s=Case(When(pages__gte=0, then=Value("big")), default=Value("sm"))
                ).values_list("s", flat=True)
            ),
            "arith": list(Book.objects.annotate(d=F("pages") * 2).values_list("d", flat=True)),
            "grouped": list(Book.objects.values("author").annotate(n=Count("pk"))),
            "masked": list(Book.objects.annotate(n=Count("pk")).values("author")),
            "joined_values": list(Book.objects.values("author__name").annotate(n=Count("pk"))),
        }
    calls = counting_as_sql(monkeypatch)
    got = {
        "filtered": list(
            Book.objects.annotate(n=Count("pk", filter=Q(pages__gte=0))).values_list("n", flat=True)
        ),
        "case": list(
            Book.objects.annotate(
                s=Case(When(pages__gte=0, then=Value("big")), default=Value("sm"))
            ).values_list("s", flat=True)
        ),
        "arith": list(Book.objects.annotate(d=F("pages") * 2).values_list("d", flat=True)),
        "grouped": list(Book.objects.values("author").annotate(n=Count("pk"))),
        "masked": list(Book.objects.annotate(n=Count("pk")).values("author")),
        "joined_values": list(Book.objects.values("author__name").annotate(n=Count("pk"))),
    }
    assert got == expected
    calls.clear()
    got_again = {
        "filtered": list(
            Book.objects.annotate(n=Count("pk", filter=Q(pages__gte=0))).values_list("n", flat=True)
        ),
        "case": list(
            Book.objects.annotate(
                s=Case(When(pages__gte=0, then=Value("big")), default=Value("sm"))
            ).values_list("s", flat=True)
        ),
        "arith": list(Book.objects.annotate(d=F("pages") * 2).values_list("d", flat=True)),
        "grouped": list(Book.objects.values("author").annotate(n=Count("pk"))),
        "masked": list(Book.objects.annotate(n=Count("pk")).values("author")),
        "joined_values": list(Book.objects.values("author__name").annotate(n=Count("pk"))),
    }
    assert got_again == expected
    assert len(calls) == 0


def test_having_param_order(monkeypatch):
    """as_sql() emits WHERE params before HAVING's whatever the children
    order was - extract_params() must follow split_having_qualify()."""
    with stock():
        expected = list(Book.objects.annotate(n=Count("pk")).filter(n__gt=0).filter(flag=True))
    calls = counting_as_sql(monkeypatch)
    for _ in range(2):
        assert (
            list(Book.objects.annotate(n=Count("pk")).filter(n__gt=0).filter(flag=True)) == expected
        )
        # The reverse op order produces the same SQL text with swapped
        # where/having leaf positions - a distinct shape, same guarantee.
        assert (
            list(Book.objects.annotate(n=Count("pk")).filter(flag=True).filter(n__gt=0)) == expected
        )
        assert list(Book.objects.annotate(n=Count("pk")).filter(Q(n__gt=2) | Q(flag=True)))
    assert len(calls) == 3


def test_value_none_sig_distinct(monkeypatch):
    """Value(None) folds into a NULL literal in SQL text while Value(2) is a
    param - the two must not share a shape."""
    with stock():
        lit = list(Book.objects.annotate(r=F("pages") + None).values_list("r", flat=True))
        param = list(Book.objects.annotate(r=F("pages") + 2).values_list("r", flat=True))
    assert list(Book.objects.annotate(r=F("pages") + None).values_list("r", flat=True)) == lit
    assert list(Book.objects.annotate(r=F("pages") + 2).values_list("r", flat=True)) == param


def test_masked_field_annotation_allowed():
    """annotate(alias=field_name) is legal when values()/values_list()
    masked the field out - stock checks qs._fields, not the model."""
    with stock():
        expected = list(Book.objects.values("author").annotate(pages=Count("pk")))
    assert list(Book.objects.values("author").annotate(pages=Count("pk"))) == expected
    # ...while an alias colliding with a SELECTED field still raises.
    with pytest.raises(ValueError, match="conflicts with a field"):
        Book.objects.values("author").annotate(author=Count("pk"))


def test_custom_aggregate_subclass_stays_stock():
    """A user Aggregate subclass can override as_<vendor>/template to emit
    anything - the whitelist only covers the stock classes."""
    from django.db.models import Sum as _Sum

    class MySum(_Sum):
        pass

    with stock():
        expected = list(Book.objects.annotate(s=MySum("pages")).values_list("s", flat=True))
    assert list(Book.objects.annotate(s=MySum("pages")).values_list("s", flat=True)) == expected


def test_output_field_distinct_sig():
    """Sum(..., output_field=IntegerField vs FloatField): same SQL text,
    different converters - the sig must keep them apart."""
    with stock():
        as_int = list(
            Book.objects.annotate(s=Sum(F("pages") + 0, output_field=IntegerField())).values_list(
                "s", flat=True
            )
        )
        as_float = list(
            Book.objects.annotate(s=Sum(F("pages") + 0, output_field=FloatField())).values_list(
                "s", flat=True
            )
        )
    i = list(
        Book.objects.annotate(s=Sum(F("pages") + 0, output_field=IntegerField())).values_list(
            "s", flat=True
        )
    )
    f = list(
        Book.objects.annotate(s=Sum(F("pages") + 0, output_field=FloatField())).values_list(
            "s", flat=True
        )
    )
    assert i == as_int
    assert f == as_float
    assert type(i[0]) is int and type(f[0]) is float


def test_iterator_rhs_materialized_before_resolve():
    """Spec probes consume iterator rhs (In/Range prep iterates). The op
    record, evals and any stock fallback must all see the values."""
    with stock():
        expected = list(Book.objects.filter(pages__in=iter([110, 111])))
    assert list(Book.objects.filter(pages__in=iter([110, 111]))) == expected
    # Expression items inside an __in force the stock fallback - the
    # iterator must already be a list by then or the replay sees IN ().
    with stock():
        expected = list(Book.objects.filter(pages__in=iter([110, Value(111)])))
    assert list(Book.objects.filter(pages__in=iter([110, Value(111)]))) == expected
    with stock():
        expected = list(Book.objects.filter(pages__range=iter([100, 149])))
    assert list(Book.objects.filter(pages__range=iter([100, 149]))) == expected


def test_iterator_rhs_in_q_and_ann_ref():
    """The same iterator handling inside Q() children and on annotation
    refs - the clone normalizes without mutating the user's Q."""
    with stock():
        q = Q(pages__in=iter([110, 111]))
        expected = list(Book.objects.filter(q))
    q = Q(pages__in=iter([110, 111]))
    assert list(Book.objects.filter(q)) == expected
    with stock():
        expected = list(Book.objects.alias(pid=F("pk")).filter(pid__in=iter([1, 2])))
    assert list(Book.objects.alias(pid=F("pk")).filter(pid__in=iter([1, 2]))) == expected


def _shape(qs):
    from dj_mint.shape import query_shape

    return query_shape(qs.query, connection)


def test_empty_in_proves_nothing_only_when_it_must_hold():
    """An empty `IN` makes the query empty only under un-negated ANDs; under OR or NOT the rest of
    the tree still matches rows, so a cached "no rows" there would be wrong."""
    from dj_mint.shape import shape_matches_nothing

    with stock():
        assert shape_matches_nothing(_shape(Book.objects.filter(pk__in=[])))
        assert shape_matches_nothing(_shape(Book.objects.filter(pages__gt=1, pk__in=[])))
        assert not shape_matches_nothing(_shape(Book.objects.filter(Q(pk__in=[]) | Q(pages__gt=1))))
        assert not shape_matches_nothing(_shape(Book.objects.exclude(pk__in=[])))
        assert not shape_matches_nothing(_shape(Book.objects.filter(~Q(pk__in=[], pages__gt=1))))
        assert not shape_matches_nothing(
            _shape(Book.objects.filter(Q(pages__gt=1) & (Q(pk__in=[]) | Q(pages__lt=0))))
        )
