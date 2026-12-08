"""Benchmarks: per-row Rust cost + end-to-end ratios vs stock Django.

Every test runs the same workload twice (stock and patched via the `impl`
fixture) so a regression is visible as mint slowing relative to its own
baseline in the same process and CI run - no stored timing constants needed.
`--benchmark-compare` / `--benchmark-compare-fail mean:10%` give history.
"""

import pytest
from django.db.models import Count
from django.db.models.base import ModelState

import dj_mint
from dj_mint.hydration import state_proto
from testapp.models import Author, Book

# --- end-to-end (includes driver + converters; the ratio is the signal) ------


def test_list(benchmark, impl, data):
    benchmark(lambda: list(Book.objects.all()))


def test_select_related(benchmark, impl, data):
    benchmark(lambda: list(Book.objects.select_related("author")))


def test_values_list(benchmark, impl, data):
    benchmark(lambda: list(Book.objects.values_list("id", "title", "doc")))


def test_values(benchmark, impl, data):
    benchmark(lambda: list(Book.objects.values("id", "title", "doc")))


def test_annotate(benchmark, impl, data):
    from django.db.models import Count

    benchmark(lambda: list(Author.objects.annotate(n=Count("books"))))


def test_small_query_parity(benchmark, impl, data):
    # The historical regression: per-iteration setup cost hurting small reads.
    pk = Book.objects.first().pk
    benchmark(lambda: Book.objects.filter(pk=pk)[:1].__iter__().__next__())


# --- eligibility coverage (binary regression signal, no timing noise) --------

FAST_SHAPES = [
    lambda: Book.objects.all(),
    lambda: Book.objects.only("id", "title"),
    lambda: Book.objects.defer("doc"),
    lambda: Book.objects.select_related("author"),
    lambda: Book.objects.select_related("author__profile"),
    lambda: Book.objects.only("id").annotate(n=Count("id")),
    lambda: Author.objects.prefetch_related("books"),
    lambda: Book.objects.filter(pages__gt=5),
]


@pytest.mark.parametrize("make", range(len(FAST_SHAPES)))
def test_still_fast_path(make, data):
    """A queryset losing eligibility is a perf regression that no timer
    catches - it's a hard failure here."""
    qs = FAST_SHAPES[make]()
    assert dj_mint.ineligible_reason(qs, allow_select_related=True, allow_annotations=True) is None


# --- synthetic per-row cost (no DB at all; tightest signal for Rust work) ----


def _synthetic_rows(n=5000):
    row = (1, "title", 10, '{"a": [1, 2]}', 1, 3)
    return [row] * n


def test_hydrate_flat_synthetic(benchmark, data):
    attnames = [f.attname for f in Book._meta.concrete_fields]
    rows = _synthetic_rows()
    proto = state_proto("default")
    benchmark(lambda: dj_mint.hydrate_rust(Book, attnames, rows, ModelState, proto))
