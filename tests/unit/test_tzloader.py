"""The backported `timestamptz` loader (tzloader.py) against Django's, on bytes and on real results.

Django 6.1 has it already: there these check that dj_mint leaves the loader alone.
"""

import datetime as dt
import zoneinfo

import pytest
from django.db import connection
from hypothesis import given
from hypothesis import strategies as st

from dj_mint.mode import MODE
from helpers import stock
from testapp.settings import is_postgres

any_psycopg = pytest.importorskip("django.db.backends.postgresql.psycopg_any")
OID = any_psycopg.types["timestamptz"].oid
STOCK_HAS_IT = hasattr(any_psycopg, "orig_tz_loader_cls")
backported = pytest.mark.skipif(STOCK_HAS_IT, reason="Django 6.1 has this loader")
NY = zoneinfo.ZoneInfo("America/New_York")
ZONES = [dt.UTC, None, NY, dt.timezone(dt.timedelta(hours=5, minutes=30)), "not a tzinfo"]


def patched():
    return hasattr(any_psycopg.BaseTzLoader.__dict__["load"], "_dj_mint_stock")


def exact(value):
    if isinstance(value, dt.datetime):
        return type(value), value.replace(tzinfo=None), value.fold, id(value.tzinfo)
    return value


def outcome(load, data):
    try:
        return exact(load(data))
    except Exception as e:
        return type(e), str(e)


def loads(values, timezone, wrap=memoryview):
    """Each value through one loader's `load`, as psycopg uses it for a column."""
    cls = type("Loader", (any_psycopg.BaseTzLoader,), {"timezone": timezone})
    load = cls(OID, None).load
    return [outcome(load, wrap(v)) for v in values]


def check(values, timezone, wrap=memoryview):
    assert patched() is not STOCK_HAS_IT
    mint = loads(values, timezone, wrap)
    with stock():
        assert mint == loads(values, timezone, wrap)


FIRST = b"2026-01-01 00:00:00+00"
ODD = [
    b"2026-07-01 03:04:05+00",
    b"2026-07-01 03:04:05.1+00",
    b"2026-07-01 03:04:05.123456+00",
    b"2026-07-01 03:04:05.1234567+00",
    b"2026-07-01 03:04:05+01",
    b"2026-07-01 03:04:05-05:30",
    b"1890-07-01 03:04:05+00:19:32",
    b"0001-01-01 00:00:00+00",
    b"9999-12-31 23:59:59.999999+00",
    b"10000-01-01 00:00:00+00",
    b"0044-03-15 00:00:00+00 BC",
    b"infinity",
    b"-infinity",
    b"2026-02-30 00:00:00+00",
    b"2026-01-01 24:00:00+00",
    b"2026-01-01T00:00:00+00",
    b"2026-01-0a 00:00:00+00",
    b"",
    b"+00",
]


@pytest.mark.parametrize("wrap", [memoryview, bytes, bytearray])
@pytest.mark.parametrize("timezone", ZONES, ids=str)
def test_odd_text(timezone, wrap):
    check([FIRST, *ODD, *ODD[::-1]], timezone, wrap)


@pytest.mark.parametrize("first", ODD)
def test_any_first_value(first):
    check([first, FIRST, *ODD], dt.UTC)


@given(
    st.lists(st.datetimes(), max_size=5),
    st.sampled_from(["+00", "+00", "+01", "-03:30", " BC"]),
    st.sampled_from(ZONES),
)
def test_fuzz_datetimes(values, suffix, timezone):
    texts = [(v.isoformat(" ").rstrip("0") if v.microsecond else v.isoformat(" ")) for v in values]
    check([FIRST, *[(t + suffix).encode() for t in texts]], timezone)


@backported
def test_the_c_loader_runs():
    loader = type("Loader", (any_psycopg.BaseTzLoader,), {"timezone": dt.UTC})(OID, None)
    assert type(loader.orig_loader).__module__.endswith("._psycopg")
    assert not hasattr(loader, "_timezone")  # psycopg's Python loader wasn't set up
    loader.load(FIRST)
    assert not hasattr(loader, "_timezone")


def test_install_and_uninstall():
    assert patched() is not STOCK_HAS_IT
    with stock():
        assert any_psycopg.BaseTzLoader.load.__module__ == any_psycopg.__name__
        assert ("__init__" in any_psycopg.BaseTzLoader.__dict__) is STOCK_HAS_IT
    assert patched() is not STOCK_HAS_IT


@backported
def test_writes_are_stock():
    cls = type("Loader", (any_psycopg.BaseTzLoader,), {"timezone": dt.UTC})
    MODE.depth += 1
    try:
        loader = cls(OID, None)
    finally:
        MODE.depth -= 1
    assert loader.orig_loader is None
    assert loader.load(FIRST) == dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


SQL = """select ts, ts + interval '123 microseconds', null::timestamptz, array[ts]
from generate_series(timestamptz '2025-10-25 00:00+00', '2025-10-27 00:00+00', '30 min') ts
order by ts"""


@pytest.mark.skipif(not is_postgres(), reason="needs Postgres (DJ_MINT_TEST_DB=postgres:NAME)")
@pytest.mark.parametrize("zone", ["UTC", "Etc/UTC", "Europe/London", "America/New_York"])
def test_session_zones(zone, django_db_blocker):
    """Real results, across a clock change, whatever zone the session is in. The zone also
    changes during a query, after psycopg has read it."""

    def rows():
        with connection.cursor() as cursor:
            cursor.execute("select set_config('TimeZone', %s, false)", [zone])
            try:
                cursor.execute(SQL)
                plain = cursor.fetchall()
                cursor.execute(
                    "select set_config('TimeZone', 'UTC', false), ts from "
                    "generate_series(timestamptz '2025-07-01', '2025-07-02', '6 hours') ts"
                )
                changed = cursor.fetchall()
            finally:
                cursor.execute("select set_config('TimeZone', 'UTC', false)")
        return [
            [[exact(x) for x in v] if isinstance(v, list) else exact(v) for v in row]
            for row in plain + changed
        ]

    with django_db_blocker.unblock():
        mint = rows()
        with stock():
            assert mint == rows()


@pytest.mark.skipif(not is_postgres(), reason="needs Postgres (DJ_MINT_TEST_DB=postgres:NAME)")
@pytest.mark.parametrize("zone", ["UTC", "Europe/Amsterdam", "America/New_York", "Asia/Kolkata"])
def test_every_era(zone, django_db_blocker):
    """Text Postgres writes from year 1 to 9999, with the old zones' offsets in seconds."""

    def rows():
        with connection.cursor() as cursor:
            cursor.execute("select set_config('TimeZone', %s, false)", [zone])
            try:
                cursor.execute(
                    "select ts from generate_series(timestamptz '0001-01-03 00:00+00', "
                    "'9999-12-29 00:00+00', '397 days 13:11:07.123457') ts"
                )
                return [exact(ts) for (ts,) in cursor.fetchall()]
            finally:
                cursor.execute("select set_config('TimeZone', 'UTC', false)")

    with django_db_blocker.unblock():
        mint = rows()
        assert len(mint) > 9000
        with stock():
            assert mint == rows()


@pytest.mark.skipif(not is_postgres(), reason="needs Postgres (DJ_MINT_TEST_DB=postgres:NAME)")
@pytest.mark.parametrize("style", ["ISO, DMY", "SQL, DMY", "German", "Postgres, MDY"])
@pytest.mark.parametrize("value", ["2026-07-01 03:04:05.5+00", "infinity", "0044-03-15 BC"])
def test_date_styles_and_errors(style, value, django_db_blocker):
    def result():
        with connection.cursor() as cursor:
            cursor.execute("select set_config('DateStyle', %s, false)", [style])
            try:
                cursor.execute("select %s::timestamptz", [value])
                return exact(cursor.fetchone()[0])
            except Exception as e:
                return type(e), str(e)
            finally:
                cursor.execute("select set_config('DateStyle', 'ISO, MDY', false)")

    with django_db_blocker.unblock():
        mint = result()
        with stock():
            assert mint == result()
