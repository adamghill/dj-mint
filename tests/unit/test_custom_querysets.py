"""A project's own QuerySet class: recorded like Django's when it only adds to it, stock otherwise.

The lazy queryset for class `Q` is a `(Q, LazyQuerySet)` subclass, so the project's methods run
first and `super()` reaches the lazy layer where it would reach QuerySet. A class that overrides a
method the lazy layer takes a shortcut past (`_clone()`, `filter()`, ...) must run stock.
"""

import copy
import gc
import pickle
import re
import weakref
from unittest import mock

import pytest
from django.db import connection, models, transaction
from django.db.models.query import ModelIterable
from django.test.utils import CaptureQueriesContext

from dj_mint import lazy
from helpers import state, stock
from testapp.models import Book


class PlainQuerySet(models.QuerySet):
    """Adds methods only."""

    label = "class default"

    def short(self):
        return self.filter(pages__lt=5)

    def by_pages(self):
        return self.order_by("-pages")

    def same_class(self):
        return self.__class__(self.model, using=self._db)

    def same_type(self):
        return type(self)(self.model, self.query.chain(), self._db)

    def tagged(self, label):
        qs = self.filter(pages__lt=5)
        qs.label = label
        return qs

    @property
    def explodes(self):
        raise AttributeError("explodes")


class ChildQuerySet(PlainQuerySet):
    def tiny(self):
        return self.short().filter(pages__lt=2)


class FetchQuerySet(models.QuerySet):
    """What django-auto-prefetch does: extra work around super()._fetch_all()."""

    calls = 0

    def _fetch_all(self):
        fresh = self._result_cache is None
        super()._fetch_all()
        type(self).calls += 1
        if fresh:
            for i, row in enumerate(self._result_cache):
                if isinstance(row, models.Model):
                    row.position = i


class SoftDeleteQuerySet(models.QuerySet):
    def delete(self):
        return self.update(flag=False)

    def update(self, **kwargs):
        return super().update(**{"title": "touched", **kwargs})


class CloneQuerySet(models.QuerySet):
    """Carries an attribute through every chain: the lazy layer never calls _clone()."""

    note = None

    def _clone(self):
        clone = super()._clone()
        clone.note = self.note
        return clone


class FilterQuerySet(models.QuerySet):
    def filter(self, *args, **kwargs):
        return super().filter(*args, **kwargs).exclude(pages=2)


class InitQuerySet(models.QuerySet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.made = True


class GetattrQuerySet(models.QuerySet):
    def __getattr__(self, name):
        if name == "magic":
            return 42
        raise AttributeError(name)


class IterQuerySet(models.QuerySet):
    def __iter__(self):
        return reversed(list(super().__iter__()))


class LabelIterable(ModelIterable):
    """Reads a project's attribute off the queryset it is given."""

    def __iter__(self):
        for row in super().__iter__():
            row.label = self.queryset.label
            yield row


RECORDED = [PlainQuerySet, ChildQuerySet, FetchQuerySet, SoftDeleteQuerySet]
STOCK_ONLY = [CloneQuerySet, FilterQuerySet, InitQuerySet, GetattrQuerySet, IterQuerySet]


_CURSOR_NAME = re.compile(r"_django_curs_\w+")  # Postgres: iterator() numbers its cursors


def snapshot(value):
    if isinstance(value, models.Model):
        return state(value)
    if isinstance(value, models.QuerySet):
        return [snapshot(row) for row in value]
    return value


def observe(fn):
    with CaptureQueriesContext(connection) as ctx:
        try:
            result = snapshot(fn())
        except Exception as e:
            result = (type(e).__name__, str(e))
    return result, [_CURSOR_NAME.sub("cursor", q["sql"]) for q in ctx.captured_queries]


def assert_matches_stock(fn):
    with stock():
        expected = observe(fn)
    for _ in range(3):  # fill, hit, hit
        assert observe(fn) == expected


CHAINS = {
    "filter": lambda qs: qs.filter(pages__lt=5).order_by("pk"),
    "exclude": lambda qs: qs.exclude(pages__gt=5).order_by("pk"),
    "slice": lambda qs: qs.order_by("pk")[2:5],
    "reverse": lambda qs: qs.order_by("pk").reverse()[:3],
    "bare slice": lambda qs: qs[:0],
    "distinct": lambda qs: qs.distinct().order_by("pk")[:3],
    "only": lambda qs: qs.only("title").order_by("pk")[:3],
    "defer": lambda qs: qs.defer("doc").order_by("pk")[:3],
    "select_related": lambda qs: qs.select_related("author").order_by("pk")[:3],
    "prefetch_related": lambda qs: qs.prefetch_related("author").order_by("pk")[:3],
    "annotate": lambda qs: qs.annotate(n=models.F("pages") + 1).order_by("pk")[:3],
    "alias": lambda qs: qs.alias(n=models.F("pages")).filter(n=1),
    "values": lambda qs: qs.values("title").order_by("pk")[:3],
    "values_list": lambda qs: qs.values_list("pk", flat=True).order_by("pk")[:3],
    "get": lambda qs: qs.get(pages=2),
    "get missing": lambda qs: qs.get(pages=-1),
    "get many": lambda qs: qs.get(pages__lt=5),
    "first": lambda qs: qs.filter(pages__lt=5).first(),
    "last": lambda qs: qs.filter(pages__lt=5).last(),
    "count": lambda qs: qs.filter(pages__lt=5).count(),
    "exists": lambda qs: qs.filter(pages__lt=5).exists(),
    "iterator": lambda qs: [state(b) for b in qs.filter(pages__lt=5).order_by("pk").iterator()],
    "in_bulk": lambda qs: len(qs.filter(pages__lt=5).in_bulk()),
    "union": lambda qs: qs.filter(pages=1).union(qs.filter(pages=2)).order_by("pk"),
    "or": lambda qs: (qs.filter(pages=1) | qs.filter(pages=2)).order_by("pk"),
    "bad field": lambda qs: qs.filter(nope=1),
    "repr": lambda qs: repr(qs.filter(pages__lt=2).order_by("pk")),
}


@pytest.mark.parametrize("cls", RECORDED + STOCK_ONLY, ids=lambda c: c.__name__)
@pytest.mark.parametrize("chain", CHAINS)
def test_chains_match_stock(cls, chain):
    assert_matches_stock(lambda: CHAINS[chain](cls(Book)))


@pytest.mark.parametrize("cls", RECORDED, ids=lambda c: c.__name__)
def test_no_query_is_realized(cls, monkeypatch):
    """The gain itself: without this a class that quietly fell back would still pass above."""

    def read():
        list(cls(Book).filter(pages__lt=5).order_by("pk"))
        cls(Book).get(pages=2)
        cls(Book).filter(pages__lt=5).count()

    read()
    monkeypatch.setattr(
        lazy.LazyQuerySet, "_realize", lambda self: pytest.fail("a Query was realized")
    )
    read()


@pytest.mark.parametrize("cls", STOCK_ONLY, ids=lambda c: c.__name__)
def test_overriding_what_the_lazy_layer_skips_runs_stock(cls):
    assert type(cls(Book).order_by("pk")) is cls


@pytest.mark.parametrize("name", ["_chain", "get", "count", "__len__", "_iterator", "_values"])
def test_every_other_override_runs_stock(name):
    cls = type("Custom", (models.QuerySet,), {name: getattr(models.QuerySet, name)})
    assert type(cls(Book).order_by("pk")) is cls


def test_chain_is_an_instance_of_the_class():
    qs = ChildQuerySet(Book).filter(pages=1)
    assert isinstance(qs, lazy.LazyQuerySet)
    assert isinstance(qs, ChildQuerySet)
    assert qs.__class__ is ChildQuerySet
    assert type(qs).__name__ == "ChildQuerySet"
    assert type(qs).__module__ == ChildQuerySet.__module__


def test_methods_chain():
    assert_matches_stock(lambda: ChildQuerySet(Book).order_by("pk").tiny())
    assert_matches_stock(lambda: ChildQuerySet(Book).short().by_pages()[:2])


def test_methods_can_build_their_own_class():
    qs = PlainQuerySet(Book).filter(pages__lt=5)
    assert type(qs.same_class()) is PlainQuerySet
    assert_matches_stock(lambda: PlainQuerySet(Book).filter(pages=1).same_class().order_by("pk"))
    assert_matches_stock(lambda: PlainQuerySet(Book).filter(pages=1).same_type().order_by("pk"))
    assert isinstance(qs.same_type(), PlainQuerySet)


def test_attributes_do_not_survive_a_chain_as_in_stock():
    def labels():
        qs = PlainQuerySet(Book).tagged("mine")
        return qs.label, qs.order_by("pk").label

    assert_matches_stock(labels)


@pytest.mark.parametrize("realize_first", [False, True])
def test_custom_iterable_sees_attributes_set_on_the_queryset(realize_first):
    def rows():
        qs = PlainQuerySet(Book).filter(pages__lt=3).order_by("pk")
        if realize_first:
            str(qs.query)
        qs.label = "mine"
        qs._iterable_class = LabelIterable
        return [row.label for row in qs]

    assert_matches_stock(rows)


def test_property_errors_are_the_projects_own():
    assert_matches_stock(lambda: PlainQuerySet(Book).filter(pages=1).explodes)


def _fetch_calls(make):
    seen = []

    class Counting(FetchQuerySet):
        def _fetch_all(self):
            super()._fetch_all()
            seen.append(len(self._result_cache))

    make(Counting(Book))
    return seen


@pytest.mark.parametrize(
    "make",
    [
        lambda qs: list(qs.filter(pages__lt=5)),
        lambda qs: list(qs.filter(author__in=Book.objects.filter(pages=1).values("author"))),
        lambda qs: list(qs.filter(pages__lt=5).extra(select={"x": "1"})),
        lambda qs: qs.filter(pages__lt=5).first(),
        lambda qs: qs.get(pages=2),
        lambda qs: qs.filter(pages__lt=5).count(),
        lambda qs: list(qs.filter(pages__lt=5).iterator()),
        lambda qs: bool(qs.filter(pages__lt=5)),
        lambda qs: list(qs.filter(pages__lt=5).order_by("author__name")),
    ],
)
@pytest.mark.parametrize("second_sight", [False, True])
def test_fetch_all_override_runs_as_often_as_in_stock(make, second_sight):
    from dj_mint.cache import set_admission

    with stock():
        expected = _fetch_calls(make)
    set_admission(second_sight=second_sight)
    for _ in range(3):
        assert _fetch_calls(make) == expected


@pytest.mark.parametrize(
    "fallback", [lazy.build._UNSEEN, lazy.evaluate._REALIZE], ids=["unseen", "realize"]
)
def test_fetch_all_override_runs_once_when_the_lazy_layer_gives_up(fallback, monkeypatch):
    """The recorded chain is then fetched by the realized queryset, which is of the project's
    class too: its override must not run a second time inside the first."""

    def read(qs):
        return list(qs.filter(pages__lt=2).order_by("pk"))

    with stock():
        expected = _fetch_calls(read)
    monkeypatch.setattr(lazy.queryset, "_lazy_rows", lambda lqs, db: fallback)
    assert _fetch_calls(read) == expected


def test_write_overrides_run_and_reach_the_database():
    def write(call):
        with transaction.atomic():
            result = call(SoftDeleteQuerySet(Book).filter(pages__in=[1, 2]))
            rows = list(Book.objects.filter(pages__in=[1, 2]).values_list("title", "flag"))
            transaction.set_rollback(True)
        return result, sorted(rows)

    assert_matches_stock(lambda: write(lambda qs: qs.delete()))
    assert_matches_stock(lambda: write(lambda qs: qs.update(pages=models.F("pages"))))
    assert write(lambda qs: qs.delete())[1] == [("touched", False)] * 2


def test_method_patched_on_later_is_noticed():
    """mock.patch.object() on a class whose verdict is already cached: get() skips filter()."""
    PlainQuerySet(Book).get(pages=2)
    calls = []

    def spy(self, *args, **kwargs):
        calls.append(kwargs)
        return models.QuerySet.filter(self, *args, **kwargs)

    with mock.patch.object(PlainQuerySet, "filter", spy, create=True):
        PlainQuerySet(Book).get(pages=2)
        ChildQuerySet(Book).get(pages=2)  # patched on a parent
    assert calls == [{"pages": 2}] * 2
    assert isinstance(PlainQuerySet(Book).order_by("pk"), lazy.LazyQuerySet)


def test_pickle_and_copies_hold_the_projects_class():
    qs = PlainQuerySet(Book).filter(pages__lt=3).order_by("pk")
    for made in (pickle.loads(pickle.dumps(qs)), copy.deepcopy(qs), copy.copy(qs)):
        assert isinstance(made, PlainQuerySet)
        assert [b.pk for b in made] == [b.pk for b in qs]
    assert b"dj_mint.lazy" not in pickle.dumps(PlainQuerySet(Book).filter(pages__lt=3))


def test_classes_are_freed():
    def use():
        cls = type("Temporary", (models.QuerySet,), {"extra_method": lambda self: self})
        list(cls(Book).filter(pages=1).extra_method())
        return weakref.ref(cls)

    ref = use()
    gc.collect()
    assert ref() is None


def test_manager_built_from_the_class():
    manager = PlainQuerySet.as_manager()
    manager.model = Book
    assert_matches_stock(lambda: manager.short().order_by("pk"))
    assert isinstance(manager.short(), lazy.LazyQuerySet)
