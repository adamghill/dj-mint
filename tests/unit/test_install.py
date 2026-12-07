"""install()/uninstall() patch Django's own iterables in place."""

import pytest
from django.db.models import Prefetch
from django.db.models.query import ModelIterable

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
