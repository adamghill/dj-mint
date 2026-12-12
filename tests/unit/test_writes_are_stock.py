"""dj_mint serves reads only: every write, and every queryset Django builds inside one, is stock.

Inside a write entry point (Model.save_base/delete, QuerySet.update/_update/delete/_raw_delete/
bulk_create/bulk_update, related-manager add/remove/clear/set/create/get_or_create/
update_or_create) the only dj_mint code allowed to run is the gate that hands the call to stock.
Each write here runs twice, mint and stock, inside a rolled-back transaction; results, SQL and
the rows left behind must match.
"""

import sys

import pytest
from django.core.exceptions import FieldError
from django.db import connection, transaction
from django.db.models import Count, F
from django.test.utils import CaptureQueriesContext

import dj_mint
from dj_mint.mode import MODE, RELATED_MANAGER_WRITES, unwrap
from dj_mint.patching import WRITE_ENTRY_POINTS
from helpers import stock
from testapp.models import Author, Book, Gadget, Place, Profile, Tag

# dj_mint functions a write may enter: the stock-mode gates themselves. Each checks MODE.depth
# first and hands the call to stock; none of the mint machinery behind them runs.
GATES = {
    "wrapper",  # mode.stock_mode_wrapper
    "_in_stock_mode",
    "mint_filter",
    "mint_exclude",
    "mint_order_by",
    "mint_select_related",
    "mint_reverse",
    "mint_distinct",
    "mint_only",
    "mint_defer",
    "mint_prefetch_related",
    "mint_getitem",
    "mint_get",
    "mint_values",
    "mint_values_list",
    "mint_annotate",
    "mint_alias",
    "mint_execute_sql",
    "mint_count",
    "mint_exists",
    "_fetch_all",
    "__iter__",
    "model_plan",
    "values_plan",
    "_fall_back",
}


def _author_with_books():
    a = Author.objects.create(name="writer", city="oslo")
    Book.objects.bulk_create([Book(title=f"w{i}", pages=i, author=a) for i in range(3)])
    Profile.objects.create(author=a, bio="bio")
    return a


def _save_existing():
    b = Book.objects.get(pk=1)
    b.pages += 1
    b.save()


def _save_new():
    Book.objects.create(title="new", pages=7)


def _save_update_fields():
    b = Book.objects.get(pk=2)
    b.title = "renamed"
    b.save(update_fields=["title"])


def _model_delete_cascades():
    a = _author_with_books()
    return a.delete()


def _queryset_delete_cascades():
    _author_with_books()
    return Author.objects.filter(name="writer").delete()


def _set_null_delete():
    a = Author.objects.create(name="maker", city="x")
    Gadget.objects.filter(pk__in=Gadget.objects.order_by("pk").values("pk")[:2]).update(maker=a)
    return a.delete()  # Gadget.maker is SET_NULL: the collector updates instead of deleting


WRITES = {
    "save existing": _save_existing,
    "save new": _save_new,
    "save update_fields": _save_update_fields,
    "lazy update": lambda: Book.objects.filter(pages__lt=3).update(pages=F("pages") + 1),
    "lazy exclude update": lambda: Book.objects.exclude(pk=1).filter(pk__lt=5).update(flag=True),
    "lazy delete": lambda: Book.objects.filter(pk__in=[3, 4]).delete(),
    "model delete cascades": _model_delete_cascades,
    "queryset delete cascades": _queryset_delete_cascades,
    "delete with SET_NULL": _set_null_delete,
    "bulk_create": lambda: len(Book.objects.bulk_create([Book(title="b", pages=1)] * 3)),
    "bulk_update": lambda: Book.objects.bulk_update(
        [Book(pk=1, title="x", pages=1), Book(pk=2, title="y", pages=2)], ["title"]
    ),
    "reverse fk create": lambda: (
        Author.objects.get(pk=1).books.create(title="rel", pages=1).pk is not None
    ),
    "reverse fk get_or_create": lambda: Author.objects.get(pk=1).books.get_or_create(title="t1")[1],
    "reverse fk update_or_create": lambda: Author.objects.get(pk=1).books.update_or_create(
        title="t2", defaults={"pages": 99}
    )[1],
    "reverse fk add": lambda: Author.objects.get(pk=2).books.add(Book.objects.get(pk=5)),
    "reverse fk set": lambda: Author.objects.get(pk=2).books.set(
        list(Book.objects.filter(pk__in=[5, 6]))
    ),
    "reverse fk remove/clear": lambda: (
        Author.objects.get(pk=1).books.clear() if Book._meta.get_field("author").null else None
    ),
    "m2m add": lambda: Author.objects.get(pk=1).tags.add(*Tag.objects.filter(pk__lte=2)),
    "m2m set": lambda: Author.objects.get(pk=1).tags.set(list(Tag.objects.filter(pk=1))),
    "m2m remove": lambda: Author.objects.get(pk=1).tags.remove(Tag.objects.get(pk=1)),
    "m2m clear": lambda: Author.objects.get(pk=1).tags.clear(),
    "m2m create": lambda: Author.objects.get(pk=1).tags.create(label="fresh").pk is not None,
    "get_or_create": lambda: Place.objects.get_or_create(
        name="nowhere", defaults={"code": "00000000-0000-0000-0000-00000000abcd"}
    )[1],
    "update_or_create": lambda: Book.objects.update_or_create(
        pk=1, defaults={"pages": F("pages") + 1}
    )[1],
}


def _snapshot():
    """Every row the writes can touch, for comparing the state each side leaves."""
    return (
        list(Book.objects.order_by("pk").values_list()),
        list(Author.objects.order_by("pk").values_list()),
        list(Author.tags.through.objects.order_by("pk").values_list()),
        list(Profile.objects.order_by("pk").values_list()),
        list(Tag.objects.order_by("pk").values_list()),
        list(Place.objects.order_by("pk").values_list()),
        list(Gadget.objects.order_by("pk").values_list("pk", "maker")),
    )


def _write_codes():
    """Code objects of Django's own write entry points. The spy tracks them itself, so it also
    notices a write dj_mint failed to wrap (MODE.depth would never be raised for it)."""
    codes = {unwrap(owner.__dict__[name]).__code__ for owner, name in WRITE_ENTRY_POINTS}
    for manager in (Author.books, Author.tags, Tag.authors):
        cls = manager.related_manager_cls  # the class-level descriptor builds it
        for name in RELATED_MANAGER_WRITES:
            if name in cls.__dict__:
                codes.add(unwrap(cls.__dict__[name]).__code__)
    return codes


def _reset_sequences():
    """Postgres sequences advance across rollbacks: restart them at each table's max id, so both
    sides give new rows the same ids."""
    from django.core.management.color import no_style

    models = [Book, Author, Author.tags.through, Profile, Tag, Place, Gadget]
    with connection.cursor() as cur:
        for sql in connection.ops.sequence_reset_sql(no_style(), models):
            cur.execute(sql)


def _run(fn):
    """(result, executed SQL, rows left behind, dj_mint frames entered outside the gates)"""
    from django.db import connections

    _reset_sequences()
    leaks = []
    codes = _write_codes()
    depth = [0]

    def spy(frame, event, arg):
        code = frame.f_code
        if code in codes:
            depth[0] += 1 if event == "call" else -1 if event == "return" else 0
        elif (
            event == "call"
            and depth[0]
            and "/dj_mint/" in code.co_filename
            and code.co_name not in GATES
        ):
            leaks.append(f"{code.co_filename.rsplit('/', 1)[-1]}:{code.co_name}")

    with transaction.atomic():
        with CaptureQueriesContext(connections["default"]) as ctx:
            sys.setprofile(spy)
            try:
                result = fn()
            finally:
                sys.setprofile(None)
        after = _snapshot()
        transaction.set_rollback(True)
    # Savepoint names carry a per-thread counter, so they differ between any two runs.
    sql = [q["sql"] for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
    return result, sql, after, leaks


@pytest.mark.parametrize("name", WRITES)
def test_write_matches_stock_and_runs_no_mint_code(data, name):
    with stock():
        expected = _run(WRITES[name])
    for run in ("cold", "warm"):
        result, sql, after, leaks = _run(WRITES[name])
        assert leaks == [], run
        assert result == expected[0], run
        assert after == expected[2], run
        assert sql == expected[1], run


def test_stock_mode_is_off_outside_writes(data):
    Book.objects.filter(pk=1).update(pages=F("pages"))
    assert MODE.depth == 0
    with pytest.raises(FieldError), transaction.atomic():
        Book.objects.filter(pk=1).update(pages=F("nope"))
    assert MODE.depth == 0  # unwound by an exception too


def test_reads_inside_a_write_are_stock(data):
    """A queryset evaluated during a write (a pre_save signal reading the database) is stock."""
    from django.db.models.signals import pre_save

    from dj_mint import iterables

    seen = []

    def reader(sender, instance, **kwargs):
        seen.append(list(Book.objects.filter(pages__lt=2)))
        seen.append(Author.objects.annotate(n=Count("books")).count())

    pre_save.connect(reader, sender=Book)
    try:
        with transaction.atomic():
            b = Book.objects.get(pk=1)
            iterables.MintModelIterable.last_reason = None
            b.save()
            transaction.set_rollback(True)
    finally:
        pre_save.disconnect(reader, sender=Book)
    with stock():
        assert seen == [list(Book.objects.filter(pages__lt=2)), Author.objects.count()]


def test_uninstall_restores_the_write_methods():
    from django.db.models import Model, QuerySet
    from django.db.models.fields import related_descriptors

    cached = Author.books.related_manager_cls  # built and cached on the descriptor already
    assert hasattr(cached.add, "_dj_mint_wrapped")
    dj_mint.uninstall()
    try:
        assert not hasattr(cached.add, "_dj_mint_wrapped")
        assert not hasattr(QuerySet.update, "_dj_mint_wrapped")
        assert not hasattr(Model.save_base, "_dj_mint_wrapped")
        assert not hasattr(
            related_descriptors.create_reverse_many_to_one_manager, "_dj_mint_wrapped"
        )
    finally:
        dj_mint.install()
    assert hasattr(QuerySet.update, "_dj_mint_wrapped")
    assert hasattr(cached.add, "_dj_mint_wrapped")
    dj_mint.install()  # idempotent: no wrapper around a wrapper
    assert not hasattr(unwrap(cached.add), "_dj_mint_wrapped")
    assert not hasattr(unwrap(QuerySet.update), "_dj_mint_wrapped")


class _WriteRouter:
    def db_for_read(self, model, **hints):
        return "default"

    def db_for_write(self, model, **hints):
        return "default"


@pytest.mark.parametrize("terminal", ["update", "delete"])
def test_write_leaves_the_queryset_as_stock_does(data, terminal):
    """Stock update() sets _for_write and clears the result cache on the queryset it was called
    on; delete() clears the cache. A lazy chain must be left the same way: evaluated before the
    write, it re-queries after it."""

    def run():
        with transaction.atomic():
            qs = Book.objects.filter(pk__in=[1, 2])
            before = list(qs.values_list("pk", "pages"))
            qs = Book.objects.filter(pk__in=[1, 2])
            list(qs)
            if terminal == "update":
                qs.update(pages=F("pages") + 100)
            else:
                qs.delete()
            state = (qs._for_write, qs._result_cache)
            after = list(qs.values_list("pk", "pages"))
            again = [(b.pk, b.pages) for b in qs]
            transaction.set_rollback(True)
        return before, state, after, again

    with stock():
        expected = run()
    assert run() == expected


EARLY_INSTALL = """
import django
from django.conf import settings

settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
import dj_mint

dj_mint.install()  # from settings, as Django's own test-suite harness does: no app registry yet
django.setup()
# A models module that uses generic relations: importing the fields module, then defining a model.
from django.contrib.contenttypes import fields
from django.db import models
from django.db.models import QuerySet


class Note(models.Model):
    items = fields.GenericRelation("contenttypes.ContentType")

    class Meta:
        app_label = "contenttypes"


assert getattr(fields.create_generic_related_manager, "_dj_mint_stock_mode", False)
assert getattr(QuerySet.update, "_dj_mint_stock_mode", False)
dj_mint.uninstall()
assert not hasattr(fields.create_generic_related_manager, "_dj_mint_wrapped")
assert not hasattr(QuerySet.update, "_dj_mint_wrapped")
print("ok")
"""


def test_install_before_the_app_registry_wraps_generic_relations():
    """install() may run before django.setup() (Django's suite harness calls it from settings):
    it must not touch the app registry, and generic relations - whose module is imported only
    once contenttypes' models load - still get their write methods wrapped."""
    import subprocess

    out = subprocess.run(
        [sys.executable, "-c", EARLY_INSTALL], capture_output=True, text=True, check=False
    )
    assert out.stdout.strip() == "ok", out.stderr
