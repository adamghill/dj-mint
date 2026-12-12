"""Relations that add their own condition to a JOIN's ON clause (`get_extra_restriction()`).

`SlugPage.descendants` has no join columns at all: its ON clause is a StartsWith restriction whose
direction flips with the side it is joined from. Keyed by join columns alone, `filter(ascendants=x)`
and `filter(descendants=x)` shared one cached SQL text and the second returned the first's rows.
Found by Django's own suite (foreign_object.test_empty_join) once related managers stopped
falling back."""

import pytest

from fuzz_helpers import differential
from helpers import stock
from testapp.models import SlugPage

SLUGS = ["a", "a/a", "a/b", "a/b/a", "x", "x/y/z"]


@pytest.fixture(scope="module", autouse=True)
def pages():
    SlugPage.objects.bulk_create([SlugPage(slug=s) for s in SLUGS])
    yield
    SlugPage.objects.all().delete()


def page(slug):
    return SlugPage.objects.get(slug=slug)


SEQUENCES = {
    "filter": [
        lambda: [p.slug for p in SlugPage.objects.filter(ascendants=page("a"))],
        lambda: [p.slug for p in SlugPage.objects.filter(descendants=page("a/b/a"))],
    ],
    "related managers": [
        lambda: [p.slug for p in page("a").descendants.all()],
        lambda: [p.slug for p in page("a/b/a").ascendants.all()],
    ],
    "values_list": [
        lambda: list(SlugPage.objects.filter(ascendants=page("a")).values_list("slug", flat=True)),
        lambda: list(
            SlugPage.objects.filter(descendants=page("a/b/a")).values_list("slug", flat=True)
        ),
    ],
    "count": [
        lambda: SlugPage.objects.filter(ascendants=page("a")).count(),
        lambda: SlugPage.objects.filter(descendants=page("a/b/a")).count(),
    ],
    "exists": [
        lambda: SlugPage.objects.filter(ascendants=page("x/y/z")).exists(),
        lambda: SlugPage.objects.filter(descendants=page("x/y/z")).exists(),
    ],
    "by pk": [
        lambda: [p.slug for p in SlugPage.objects.filter(ascendants__pk=page("a").pk)],
        lambda: [p.slug for p in SlugPage.objects.filter(descendants__pk=page("a/b/a").pk)],
    ],
}


@pytest.mark.parametrize("name", list(SEQUENCES))
@pytest.mark.parametrize("order", ["forward", "backward"])
def test_each_direction_keeps_its_own_join(name, order):
    steps = SEQUENCES[name] if order == "forward" else SEQUENCES[name][::-1]
    got = [[step() for step in steps] for _ in range(2)]  # cold, then warm
    with stock():
        expected = [step() for step in steps]
    assert got == [expected] * 2


def test_fuzzed_chains_still_match():
    """The guard only refuses such joins: ordinary relation chains keep matching stock."""
    chains = [([("filter", {"author__name": "1"})], None, "list")] * 2
    assert not differential(chains)
