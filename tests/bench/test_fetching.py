"""fetching.py's comparison: the variants return the same rows and run the queries they claim to.

No timing assertions: this checks that the benchmark compares what it says it compares.
"""

import django
import fetching
import pytest
from django.db import transaction


@pytest.fixture
def one_author_each(data, django_db_blocker):
    """Rows of fetching.py's own, in a transaction that is rolled back: `data` shares 10 authors."""
    with django_db_blocker.unblock(), transaction.atomic():
        fetching.Book.objects.all().delete()
        fetching.add_data(5)
        yield
        transaction.set_rollback(True)


def test_every_variant_matches_stock_and_runs_the_expected_queries(one_author_each):
    counts = {name: fetching.check(name, fns) for name, fns in fetching.workloads((5,)).items()}

    assert set(counts["get()"].values()) == {1}
    assert set(counts["list, 5 rows"].values()) == {1}
    assert set(counts["select_related, 5 rows"].values()) == {1}
    expected = {"default": 6, "auto-prefetch": 2, "prefetch_related": 2}
    if django.VERSION >= (6, 1):
        expected["fetch peers"] = 2
    assert counts["read foreign key, 5 rows"] == expected


def test_check_rejects_variants_that_return_different_rows(one_author_each):
    books = fetching.Book.objects.order_by("pk")
    with pytest.raises(AssertionError, match="other variants' rows"):
        fetching.check("list", {"a": lambda: list(books.all()), "b": lambda: list(books.all()[:2])})


def test_quick_run_renders_every_variant(one_author_each):
    results = fetching.collect((5,), min_time=0.001, passes=1)
    table = fetching.render(results)
    for variant in (*fetching.variants(), "prefetch_related"):
        assert variant in table
