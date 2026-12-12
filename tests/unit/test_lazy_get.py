"""get() / first() / last() on lazy chains: same results, errors and messages as stock, and no
real Query built along the way (stock's get() touches `clone.query` and so realizes one)."""

import pytest
from django.db.models import Count, Q

from dj_mint import lazy
from helpers import outcome, stock
from testapp.models import Author, Book

CASES = {
    "get-pk": lambda: Book.objects.get(pk=3),
    "get-pk-str": lambda: Book.objects.get(pk="3"),
    "get-missing": lambda: Book.objects.get(pk=10**9),
    "get-multiple": lambda: Book.objects.get(pages__lt=5),
    "get-multiple-big": lambda: Book.objects.filter(pages__gte=0).get(),
    "get-kwargs-chain": lambda: Book.objects.filter(pages__gt=1).get(title="t7"),
    "get-q": lambda: Book.objects.get(Q(pk=2) | Q(pk=10**9)),
    "get-no-args-one": lambda: Book.objects.filter(pk=4).get(),
    "get-select-related": lambda: Book.objects.select_related("author").get(pk=2).author.name,
    "get-annotate": lambda: Book.objects.annotate(n=Count("pk")).get(pk=2).n,
    "get-values": lambda: Book.objects.values("title").get(pk=2),
    "get-values-list": lambda: Book.objects.values_list("title", flat=True).get(pk=2),
    "get-ordered": lambda: Book.objects.order_by("-pages").get(pk=2),
    "get-reversed": lambda: Book.objects.order_by("pages").reverse().get(pk=2),
    "get-bad-field": lambda: Book.objects.get(nope=1),
    "get-bad-lookup": lambda: Book.objects.get(pages__nope=1),
    "get-sliced": lambda: Book.objects.all()[:5].get(pk=2),
    "get-sliced-noargs": lambda: Book.objects.filter(pk=2)[:5].get(),
    "get-after-eval": lambda: _evaluated().get(pk=2),
    "get-for-update": lambda: Book.objects.select_for_update().filter(pk=2).get().pk,
    "get-distinct": lambda: Book.objects.distinct().get(pk=2),
    "get-using": lambda: Book.objects.using("default").get(pk=2),
    "get-related-manager": lambda: Author.objects.get(name="alice").books.get(pk=2),
    "first": lambda: Book.objects.filter(pages__gt=3).first(),
    "first-none": lambda: Book.objects.filter(pages__gt=10**6).first(),
    "first-ordered": lambda: Book.objects.order_by("-pages").first(),
    "first-unordered-annotated": lambda: Book.objects.annotate(n=Count("author")).first(),
    "first-unordered-plain-annotated": lambda: Book.objects.annotate(n=Count("pk")).first(),
    "first-order-cleared": lambda: Book.objects.filter(pages__gt=3).order_by().first(),
    "first-sliced": lambda: Book.objects.filter(pages__gt=3)[2:6].first(),
    "first-sliced-ordered": lambda: Book.objects.order_by("pages")[2:6].first(),
    "first-values": lambda: Book.objects.filter(pages__gt=3).values("title").first(),
    "first-select-related": lambda: Book.objects.select_related("author").first(),
    "last": lambda: Book.objects.filter(pages__gt=3).last(),
    "last-none": lambda: Book.objects.filter(pages__gt=10**6).last(),
    "last-ordered": lambda: Book.objects.order_by("-pages").last(),
    "last-order-cleared": lambda: Book.objects.order_by().last(),
    "last-sliced": lambda: Book.objects.order_by("pages")[2:6].last(),
    "last-annotated": lambda: Book.objects.annotate(n=Count("author")).last(),
    "author-ordered-meta": lambda: Author.objects.filter(name__startswith="a").first(),
}


def _evaluated():
    qs = Book.objects.filter(pages__gt=0)
    list(qs)
    return qs


def describe(value):
    """Comparable form: instances by (class, pk, __dict__), everything else as is."""
    if hasattr(value, "_state"):
        return (type(value).__name__, {k: v for k, v in value.__dict__.items() if k != "_state"})
    return value


def run(fn):
    result = outcome(fn)
    if isinstance(result, type):  # outcome() reduces exceptions to their class
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            return (type(e).__name__, str(e))
    return describe(result)


@pytest.mark.parametrize("name", CASES)
def test_matches_stock(name):
    fn = CASES[name]
    first_call = run(fn)  # cold
    second_call = run(fn)  # warm
    with stock():
        expected = run(fn)
    assert first_call == expected
    assert second_call == expected


def test_get_error_messages_are_exact():
    with stock():
        missing = run(CASES["get-missing"])
        many = run(CASES["get-multiple"])
        many_big = run(CASES["get-multiple-big"])
    assert missing == ("DoesNotExist", "Book matching query does not exist.")
    assert many[0] == "MultipleObjectsReturned" and "it returned" in many[1]
    assert "more than 20" in many_big[1]
    assert run(CASES["get-missing"]) == missing
    assert run(CASES["get-multiple"]) == many
    assert run(CASES["get-multiple-big"]) == many_big


@pytest.mark.parametrize(
    "name",
    [
        "get-pk",
        "get-missing",
        "get-kwargs-chain",
        "get-q",
        "first",
        "first-ordered",
        "last",
        "last-ordered",
    ],
)
def test_no_query_is_realized(name, monkeypatch):
    """The point of the lazy get()/first()/last(): once a shape is cached (the first call per
    shape builds a real query to verify against Django), no stock Query is built for it."""
    run(CASES[name])  # cold: fills the shape cache (realizes once, by design)
    realized = []
    original = lazy.LazyQuerySet._realize

    def spy(self):
        if self._realized is None:
            realized.append(name)
        return original(self)

    monkeypatch.setattr(lazy.LazyQuerySet, "_realize", spy)
    run(CASES[name])
    run(CASES[name])
    assert not realized


def test_get_sql_matches_stock():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def captured(fn):
        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as ctx:
            outcome(fn)
        return [q["sql"] for q in ctx.captured_queries]

    for name in ("get-pk", "get-multiple", "get-kwargs-chain", "first", "first-ordered", "last"):
        mint = captured(CASES[name])
        with stock():
            assert mint == captured(CASES[name]), name


def test_values_with_expressions_skips_the_lazy_annotate_path(monkeypatch):
    """Stock values(**expr) calls self.annotate() internally. That nested call must go straight to
    stock: recording a lazy annotate (and keying its expressions) only to have stock's `.query`
    access realize it again was ~35% extra work per call, invisible to frame-count gates."""
    from django.db.models import F

    seen = []
    original = lazy._lazy_annotate
    monkeypatch.setattr(
        lazy, "_lazy_annotate", lambda *a, **k: (seen.append(1), original(*a, **k))[1]
    )
    got = list(Book.objects.filter(pages__lt=5).values(t=F("title")))
    assert not seen
    with stock():
        assert got == list(Book.objects.filter(pages__lt=5).values(t=F("title")))
    # and the flag must not leak into the next, ordinary annotate
    list(Book.objects.annotate(x=F("pages") + 1)[:1])
    assert seen
