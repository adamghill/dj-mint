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

import pytest

from testapp.settings import configure, drop_leftover_tables

configure(["testapp"])  # NOT dj_mint: patch explicitly per test

from django.db import connection  # noqa: E402

import dj_mint  # noqa: E402
from testapp.models import Author, Book, Tag  # noqa: E402

N_BOOKS = 2000


@pytest.fixture(scope="session", autouse=True)
def data(django_db_blocker):  # we create the schema ourselves; pytest-django must not block it
    with django_db_blocker.unblock():
        yield from _populate()


def _populate():
    drop_leftover_tables(connection)
    with connection.schema_editor() as ed:
        for m in (Tag, Author, Book):  # Author's M2M through table needs Tag (enforced on Postgres)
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
        for m in (Book, Author, Tag):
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
