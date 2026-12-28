"""The DJ_MINT setting (kill switch) and dj_mint.stats()."""

import pytest
from django.apps import apps
from django.db.models.query import ModelIterable, QuerySet
from django.test import override_settings

import dj_mint
from dj_mint import lazy
from helpers import stock
from testapp.models import Book


@pytest.fixture
def reinstalled():
    """Put the global install back however the test left it."""
    yield
    dj_mint.install()


def _ready(**options):
    with override_settings(DJ_MINT=options):
        apps.get_app_config("dj_mint").ready()


def test_enabled_false_installs_nothing(reinstalled):
    dj_mint.uninstall()
    _ready(ENABLED=False)
    assert ModelIterable.__iter__ is not dj_mint.MintModelIterable.__iter__
    assert QuerySet.filter is lazy.stock._STOCK_FILTER


def test_lazy_false_keeps_hydration_but_not_the_lazy_layer(reinstalled):
    dj_mint.uninstall()
    _ready(LAZY=False)
    assert ModelIterable.__iter__ is dj_mint.MintModelIterable.__iter__
    assert QuerySet.filter is lazy.stock._STOCK_FILTER
    assert not isinstance(Book.objects.filter(pk=1), lazy.LazyQuerySet)
    with stock():
        expected = list(Book.objects.order_by("pk").values_list("title", flat=True))
    assert list(Book.objects.order_by("pk").values_list("title", flat=True)) == expected


def test_default_installs_everything(reinstalled):
    dj_mint.uninstall()
    _ready()
    assert QuerySet.filter is not lazy.stock._STOCK_FILTER
    assert ModelIterable.__iter__ is dj_mint.MintModelIterable.__iter__


def test_stats_counts_shapes_and_fallbacks(data):
    before = dj_mint.stats()
    list(Book.objects.filter(pk=1))
    list(Book.objects.filter(title="x").order_by("pk"))
    after = dj_mint.stats()
    assert set(after) == {"shapes", "shapes_fallback", "lazy_fallback", "memos"}
    assert after["shapes"] >= before["shapes"] + 1
    assert after["shapes_fallback"] == 0
