"""Params that depend on the current timezone are never served across timezones.

Extract/Trunc transforms (made__year, made__date, made__hour, ...) and YearLookup bounds read the
*current* timezone when they compile; a plain column lookup never does. The lazy layer keys its
params memo by the timezone name only for leaves that can depend on it (`lazy.params._tz_free`), so a
plain filter doesn't pay for asking. Each chain here runs warm under one timezone, then under
another: every run must match stock under the same timezone.
"""

import datetime
import zoneinfo

import pytest
from django.db import connection
from django.db.models.functions import TruncDay, TruncHour
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fuzz_helpers import create_rows
from helpers import stock
from testapp.models import Gadget

G = Gadget.objects
ZONES = ["UTC", "Asia/Tokyo", "America/Chicago", "Asia/Kolkata"]
WHEN = datetime.datetime(2024, 1, 1, 22, 30, tzinfo=datetime.UTC)


@pytest.fixture(scope="module", autouse=True)
def rows():
    cleanup = create_rows()
    yield
    cleanup()


CHAINS = {
    "year": lambda: G.filter(made__year=2024),
    "year gt": lambda: G.filter(made__year__gt=2023),
    "date": lambda: G.filter(made__date=WHEN.date()),
    "hour": lambda: G.filter(made__hour=22),
    "month in": lambda: G.filter(made__month__in=[1, 12]),
    "plain datetime": lambda: G.filter(made__gte=WHEN),
    "plain date": lambda: G.filter(day__year=2024),
    "annotate trunc": lambda: G.annotate(d=TruncDay("made")).filter(pk__gt=0),
    "filter on trunc": lambda: G.annotate(h=TruncHour("made")).filter(h__gte=WHEN),
    "count year": lambda: G.filter(made__year=2024),
}


def _run(name):
    qs = CHAINS[name]().order_by("pk")
    with CaptureQueriesContext(connection) as ctx:
        if name.startswith("count"):
            result = qs.count()
        else:
            result = [(g.pk, getattr(g, "d", None), getattr(g, "h", None)) for g in qs]
    return result, [q["sql"] for q in ctx.captured_queries]


@pytest.mark.parametrize("name", list(CHAINS))
def test_params_follow_the_current_timezone(name):
    for zone in ZONES + ZONES[::-1]:
        with timezone.override(zoneinfo.ZoneInfo(zone)):
            got = _run(name)
            with stock():
                expected = _run(name)
        assert got == expected, zone


def test_plain_filters_do_not_ask_for_the_timezone(monkeypatch):
    """The saving itself: a warm plain filter never calls get_current_timezone_name()."""
    list(G.filter(slug="g1", pk__gt=0))
    list(G.filter(slug="g1", pk__gt=0))
    calls = []
    real = timezone.get_current_timezone_name
    monkeypatch.setattr(timezone, "get_current_timezone_name", lambda: calls.append(1) or real())
    list(G.filter(slug="g2", pk__gt=1))
    assert calls == []
