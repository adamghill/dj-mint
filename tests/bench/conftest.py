"""Performance tests for dj_mint (pytest-benchmark).

    pytest tests/bench                        # in-memory SQLite
    DJ_MINT_TEST_DB=postgres:mydb pytest tests/bench
    pytest tests/bench --benchmark-compare    # vs last run
    pytest tests/bench --benchmark-histogram

Three things are measured separately:

- per-row Rust cost (synthetic rows, no DB - the most stable signal)
- end-to-end vs stock in the same process (ratios absorb machine noise)
- fast-path eligibility coverage (a "perf regression" here is binary: a
  queryset that silently falls back to stock shows up as a hard failure,
  not a timing wobble)
"""

import os
import sys

import django
import pytest
from django.conf import settings

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

if not settings.configured:
    db = os.environ.get("DJ_MINT_TEST_DB", "")
    if db.startswith("postgres:"):
        DATABASE = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db.split(":", 1)[1],
            "USER": "postgres",
            "HOST": os.environ.get("DJ_MINT_TEST_HOST", "/tmp"),
        }
        if pw := os.environ.get("DJ_MINT_TEST_PASSWORD"):
            DATABASE["PASSWORD"] = pw
    else:
        DATABASE = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    settings.configure(
        DATABASES={"default": DATABASE},
        INSTALLED_APPS=["testapp"],  # NOT dj_mint: patch explicitly per test
        USE_TZ=True,
        SECRET_KEY="x",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connection  # noqa: E402

import dj_mint  # noqa: E402
from testapp.models import Author, Book  # noqa: E402

N_BOOKS = 2000


@pytest.fixture(scope="session", autouse=True)
def data():  # no pytest-django; create the schema manually
    with connection.schema_editor() as ed:
        for m in (Author, Book):
            ed.create_model(m)
    authors = [Author.objects.create(name=f"a{i}", city="nyc") for i in range(10)]
    Book.objects.bulk_create(
        Book(
            title=f"t{i}",
            pages=i,
            doc={"z": i, "a": [1.5, None]},
            flag=i % 2 == 0,
            author=authors[i % 10],
        )
        for i in range(N_BOOKS)
    )
    yield
    with connection.schema_editor() as ed:
        for m in (Book, Author):
            ed.delete_model(m)


@pytest.fixture(params=["stock", "mint"])
def impl(request):
    """Each benchmark runs once stock, once patched - the stock number is the
    baseline, so a regression shows as the mint run slowing relative to its own
    stock run, not relative to a stored constant."""
    if request.param == "mint":
        dj_mint.install()
    try:
        yield request.param
    finally:
        dj_mint.uninstall()


def drain(qs):
    return list(qs)
