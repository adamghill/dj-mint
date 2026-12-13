"""Several database aliases: the shape cache, plan caches and params memos must be keyed per
database. "other" is in-memory SQLite with *different rows* than "default" - so a shape compiled
or a param memoized for one alias and served for the other returns visibly wrong rows. On
Postgres runs the two aliases also differ in vendor (boolean rendering, quoting, casts).
"""

import pytest
from django.db import connections
from django.db.models import F, Q
from django.test import override_settings

from dj_mint.cache import SHAPE_CACHE
from helpers import stock
from testapp.models import Author, Book, Profile, Tag


@pytest.fixture(scope="module", autouse=True)
def other_db():
    conn = connections["other"]
    models = (Tag, Author, Book, Profile)
    with conn.schema_editor() as ed:
        for m in models:
            ed.create_model(m)
    a = Author.objects.using("other").create(name="zed", city="rome")
    Profile.objects.using("other").create(author=a, bio="other-bio")
    Book.objects.using("other").bulk_create(
        [
            Book(title=f"o{i}", pages=i * 10, doc={"o": i}, flag=bool(i % 2), author=a)
            for i in range(40)
        ]
        + [Book(title="t1", pages=1, doc=None, flag=False)]  # same title as a default-db row
    )
    yield
    with conn.schema_editor() as ed:
        for m in reversed(models):
            ed.delete_model(m)


def queries(alias):
    """The same query *shapes* against `alias`, with values that exist in only one database."""
    mgr = Book.objects.using(alias)
    return {
        "filter": lambda: [b.pk for b in mgr.filter(title="t1")],
        "filter-other": lambda: [b.pk for b in mgr.filter(title="o3")],
        "gt": lambda: [b.pk for b in mgr.filter(pages__gt=100).order_by("pk")],
        "in": lambda: [b.pk for b in mgr.filter(pages__in=[1, 10, 20, 30]).order_by("pk")],
        "count": lambda: mgr.filter(pages__lt=50).count(),
        "exists": lambda: mgr.filter(title="o39").exists(),
        "bool": lambda: [b.pk for b in mgr.filter(flag=True).order_by("pk")],
        "not-bool": lambda: [b.pk for b in mgr.exclude(flag=1).order_by("pk")],
        "select_related": lambda: [
            (b.pk, b.author and b.author.name)
            for b in mgr.select_related("author").order_by("pk")[:5]
        ],
        "join": lambda: [b.pk for b in mgr.filter(author__name="zed").order_by("pk")[:3]],
        "values": lambda: list(
            mgr.filter(pages__lt=30).order_by("pk").values("id", "title", "doc")
        ),
        "values_list": lambda: list(mgr.order_by("pk").values_list("pk", "title")[:4]),
        "iterator": lambda: [b.pk for b in mgr.filter(pages__lt=60).iterator(chunk_size=3)],
        "annotate": lambda: [
            (b.pk, b.d) for b in mgr.annotate(d=F("pages") * 2).filter(pages__lt=30).order_by("pk")
        ],
        "q": lambda: [b.pk for b in mgr.filter(Q(title="t1") | Q(title="o1")).order_by("pk")],
        "first": lambda: getattr(mgr.order_by("pk").first(), "title", None),
        "slice": lambda: [b.title for b in mgr.order_by("-pk")[1:4]],
        "profile": lambda: [
            (p.pk, p.bio) for p in Profile.objects.using(alias).select_related("author")
        ],
    }


def snapshot():
    return {alias: {k: fn() for k, fn in queries(alias).items()} for alias in ("default", "other")}


def test_databases_hold_different_rows():
    """Guard: if the aliases returned the same rows these tests would prove nothing."""
    snap = snapshot()
    differing = [k for k in snap["default"] if snap["default"][k] != snap["other"][k]]
    assert len(differing) >= 10, differing


@pytest.mark.parametrize("order", [("default", "other"), ("other", "default")])
def test_same_shapes_on_both_aliases_match_stock(order):
    with stock():
        expected = snapshot()
    # warm the shape on one alias, then run it on the other, repeatedly and interleaved
    for _ in range(3):
        for alias in order:
            got = {k: fn() for k, fn in queries(alias).items()}
            assert got == expected[alias], [k for k in got if got[k] != expected[alias][k]]


def test_interleaved_query_by_query():
    with stock():
        expected = snapshot()
    names = list(queries("default"))
    for name in names + names[::-1]:
        for alias in ("default", "other", "other", "default"):
            assert queries(alias)[name]() == expected[alias][name], (name, alias)


def test_shape_cache_keys_include_the_database():
    SHAPE_CACHE.clear()
    list(Book.objects.using("default").filter(pages=1))
    list(Book.objects.using("other").filter(pages=1))
    dbs = {k[1] for k in SHAPE_CACHE if isinstance(k, tuple) and len(k) > 2 and k[0] is Book}
    assert {"default", "other"} <= dbs


class ReadReplicaRouter:
    """Reads of Book/Author go to "other", everything else (and all writes) to default."""

    def db_for_read(self, model, **hints):
        return "other" if model in (Book, Author, Profile) else None

    def db_for_write(self, model, **hints):
        return None

    def allow_relation(self, *a, **kw):
        return True

    def allow_migrate(self, *a, **kw):
        return True


def routed():
    return {
        "filter": [b.pk for b in Book.objects.filter(title="o3")],
        "count": Book.objects.filter(pages__lt=50).count(),
        "exists": Book.objects.filter(title="t1").exists(),
        "values": list(Book.objects.filter(pages__lt=30).order_by("pk").values("id", "title")),
        "select_related": [
            (b.pk, b.author and b.author.name)
            for b in Book.objects.select_related("author").order_by("pk")[:4]
        ],
        "related-manager": [b.pk for b in Author.objects.get(name="zed").books.order_by("pk")[:3]],
        "iterator": [b.pk for b in Book.objects.filter(pages__lt=60).iterator()],
        "tags": list(Tag.objects.values_list("label", flat=True).order_by("pk")),  # default db
        "db-of-instance": Book.objects.filter(title="o1").first()._state.db,
    }


def test_database_router_matches_stock():
    with override_settings(DATABASE_ROUTERS=[ReadReplicaRouter()]):
        with stock():
            expected = routed()
        for _ in range(3):  # cold, warm, warm
            assert routed() == expected
    assert expected["db-of-instance"] == "other"


def titled():
    return [b.pk for b in Book.objects.filter(title="t1")]


def test_router_changes_apply_to_a_warm_cache():
    """Same queryset shape, routed to a different database once the router changes."""
    with stock():
        expected_plain = titled()
        with override_settings(DATABASE_ROUTERS=[ReadReplicaRouter()]):
            expected_routed = titled()
    plain = titled()
    with override_settings(DATABASE_ROUTERS=[ReadReplicaRouter()]):
        routed_pks = titled()
    again = titled()
    assert plain == again == expected_plain
    assert routed_pks == expected_routed
    assert plain != routed_pks  # the guard: the two databases do answer differently


class CountingRouter:
    """Counts db_for_read calls: routers may log, meter or branch on every call."""

    def __init__(self):
        self.reads = 0

    def db_for_read(self, model, **hints):
        self.reads += 1

    def db_for_write(self, model, **hints):
        return None

    def allow_relation(self, *a, **kw):
        return True

    def allow_migrate(self, *a, **kw):
        return True


ROUTER_CASES = {
    "get": lambda: Book.objects.get(pk=3),
    "get-missing": lambda: Book.objects.filter(pk=10**9).first(),
    "first": lambda: Book.objects.filter(pages__gt=2).first(),
    "last": lambda: Book.objects.filter(pages__gt=2).last(),
    "list": lambda: list(Book.objects.filter(pages__gt=2)),
    "values": lambda: list(Book.objects.filter(pages__gt=2).values("id")),
    "ordered-slice": lambda: list(Book.objects.filter(pages__gt=2).order_by("pk")[:3]),
    "count": lambda: Book.objects.filter(pages__gt=2).count(),
    "exists": lambda: Book.objects.filter(pages__gt=2).exists(),
    "iterator": lambda: list(Book.objects.filter(pages__gt=2).iterator()),
    "refresh": lambda: Book.objects.filter(pk=3).first().refresh_from_db(),
    # values() whose query the shape cache does not take (a subquery): values_plan() then
    # compiles it directly, and used to ask the router a second time for that.
    # Chains the lazy layer records but then gives back to stock (a multi-valued exclude it does
    # not build, an empty `in` it cannot cache): list() asked the router again for the stock fetch.
    "lazy-fallback-exclude-multi": lambda: list(Author.objects.exclude(books__pages__gt=1)),
    "lazy-fallback-in-empty": lambda: list(Book.objects.filter(pk__in=[])),
    "lazy-fallback-iterator": lambda: list(Author.objects.exclude(books__pages__gt=1).iterator()),
    "values-subquery": lambda: list(
        Book.objects.filter(author__in=Author.objects.filter(name="a1")).values("id")
    ),
    "values-list-subquery-iterator": lambda: list(
        Book.objects.filter(author__in=Author.objects.filter(name="a1"))
        .values_list("id", flat=True)
        .iterator()
    ),
}


@pytest.mark.parametrize("name", ROUTER_CASES)
def test_router_is_not_consulted_more_often_than_stock(name):
    def reads():
        router = CountingRouter()
        with override_settings(DATABASE_ROUTERS=[router]):
            before = router.reads
            ROUTER_CASES[name]()
            return router.reads - before

    with stock():
        expected = reads()
    # Never more often than stock (a router may log, meter or branch on each call; Django's own
    # suite asserts `db_for_read` is called once). Fewer is harmless: iterator() asks once.
    assert reads() <= expected  # cold: the first evaluation verifies against a real queryset
    assert reads() <= expected  # warm
