"""install()/uninstall() patch Django's own iterables in place."""

import pytest
from django.db.models import Prefetch
from django.db.models.query import ModelIterable, QuerySet

import dj_mint
from helpers import outcome, stock
from testapp.models import Author, Book


def test_install_patches_in_place():
    assert ModelIterable.__iter__ is dj_mint.MintModelIterable.__iter__
    assert type(Book.objects.all()._iterable_class) is type(ModelIterable)
    assert Book.objects.all()._iterable_class is ModelIterable  # class identity kept


def test_uninstall_restores():
    with stock():
        assert ModelIterable.__iter__ is not dj_mint.MintModelIterable.__iter__
        assert QuerySet._fetch_all is not dj_mint.iterables._fetch_all
    assert QuerySet._fetch_all is dj_mint.iterables._fetch_all


def test_fetch_all_skips_the_iterable_generator(monkeypatch):
    """list(qs) -> _fetch_all() materialises natively; __iter__ is never called."""
    with stock():
        expected = [b.title for b in Book.objects.order_by("pk")]
    monkeypatch.setattr(ModelIterable, "__iter__", lambda self: 1 / 0 or iter(()))
    assert [b.title for b in Book.objects.order_by("pk")] == expected
    assert list(Book.objects.none()) == []  # EmptyResultSet -> [], no __iter__
    # _result_cache is a real list, as stock leaves it.
    qs = Book.objects.order_by("pk")
    list(qs)
    assert type(qs._result_cache) is list
    assert len(qs._result_cache) == Book.objects.count()


@pytest.mark.parametrize(
    "make",
    [
        lambda: Book.objects.in_bulk(),
        lambda: Book.objects.values("id", "title").in_bulk(),
        lambda: Book.objects.values_list("id", "title").in_bulk(),
        lambda: Book.objects.values_list("id", "title", named=True).in_bulk(),
        lambda: Book.objects.values_list("id", flat=True).in_bulk(),
    ],
    ids=["models", "values", "values_list", "named", "flat"],
)
def test_in_bulk_all_iterables(make):
    # issubclass() checks in in_bulk() must still see Django's classes.
    with stock():
        expected = outcome(make)
    assert outcome(make) == expected  # incl. TypeError on old Django


def test_prefetch_with_stock_subclass():
    class ThirdPartyIterable(ModelIterable):  # e.g. a library's iterable
        pass

    qs = Book.objects.all()
    qs._iterable_class = ThirdPartyIterable
    authors = list(Author.objects.prefetch_related(Prefetch("books", queryset=qs)))
    assert len(authors[0].books.all()) == 150


def test_named_values_list():
    with stock():
        expected = list(Book.objects.values_list("id", "title", named=True))
    assert list(Book.objects.values_list("id", "title", named=True)) == expected
