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

from testapp.settings import configure

configure(["testapp"])  # NOT dj_mint: patch explicitly per test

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
