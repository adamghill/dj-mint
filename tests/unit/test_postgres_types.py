"""Postgres-only column types (ArrayField, nested arrays, HStoreField): conversion plans and
lookups on them, warm cache vs stock. Skipped unless DJ_MINT_TEST_DB=postgres:NAME.

The seeded/hypothesis fuzzers cover these too (the "pgthing" target); the cases here pin the
specific traps: equal-but-different values (`[1]` vs `[1.0]` vs `[True]`), NULL vs empty,
transforms (`__0`, `__len`), nested arrays, and hstore's text-only values.
"""

import pytest

from fuzz_helpers import differential, run
from testapp.settings import is_postgres

if is_postgres():
    from fuzz_helpers import DATES, DAYS, SPANS, TIMES

pytestmark = pytest.mark.skipif(
    not is_postgres(), reason="needs Postgres (DJ_MINT_TEST_DB=postgres:NAME)"
)

TERMINALS = ["list", "count", "exists", "values", "vlist", "iterator", "first", "flat"]


def chain(steps, terminal="list", sl=None):
    return ([("target", "pgthing"), *steps], sl, terminal)


def check(chains):
    # Both sides raising the same exception counts as "equal" to the differential, so make sure
    # these hand-written cases really run (a typo'd lookup would otherwise pass silently).
    raised = [
        (c[0][1:], out[1])
        for c in chains
        if isinstance(out := run(c)[0], tuple) and out[:1] == ("EXC",)
    ]
    assert not raised, raised[:3]
    bad = differential(chains)
    assert not bad, "\n".join(
        f"{c}\n  mint : {str(m)[:300]}\n  stock: {str(s)[:300]}" for c, m, s in bad[:3]
    )


@pytest.mark.parametrize("terminal", TERMINALS)
def test_array_lookups_warm(terminal):
    cases = [
        {"tags__contains": ["a"]},
        {"tags__contains": ["a", "b"]},
        {"tags__contained_by": ["a", "b"]},
        {"tags__overlap": ["b", "1"]},
        {"tags": ["a", "b"]},
        {"tags": []},
        {"tags__len": 1},
        {"tags__len": 0},
        {"tags__isnull": False},
        {"nums": [1, 2]},
        {"nums": None},
        {"nums__isnull": True},
        {"nums__0": 1},
        {"nums__1": 2},
        {"nums__0_1": [1]},
    ]
    check([chain([("filter", c)], terminal) for c in cases + cases[::-1]])


@pytest.mark.parametrize(
    "pair", [([1], [1.0]), ([1], [True]), ([1, 2], [1.0, 2.0]), ([1, None], [1])]
)
def test_equal_array_values_do_not_share_params(pair):
    first, second = pair
    steps = lambda v: [("filter", {"nums__contains": v})]  # noqa: E731
    check(
        [
            chain(steps(v), t)
            for v in (first, second, first, second)
            for t in ("list", "count", "values")
        ]
    )


def test_array_in_lookup_dedupes_after_prep():
    check(
        [
            chain([("filter", {"tags__in": v})])
            for v in ([["a"]], [["a"], ["a"]], [["a"], ["a", "b"]], [[]], [["a"]], [["1"], ["1"]])
        ]
    )


@pytest.mark.parametrize("terminal", TERMINALS)
def test_nested_arrays(terminal):
    cases = [
        {"grid": [[1, 2], [3, 4]]},
        {"grid": [[1, 2]]},
        {"grid__isnull": True},
        {"grid__0_1": [1, 2]},
    ]
    check([chain([("filter", c)], terminal) for c in cases + cases[::-1]])


@pytest.mark.parametrize("terminal", TERMINALS)
def test_hstore_lookups(terminal):
    cases = [
        {"attrs__contains": {"k": "v"}},
        {"attrs__contains": {"j": "w"}},
        {"attrs__has_key": "k"},
        {"attrs__has_key": "zz"},
        {"attrs__has_keys": ["k", "j"]},
        {"attrs__has_any_keys": ["j", "zz"]},
        {"attrs": {"k": "v"}},
        {"attrs": {}},
        {"attrs__isnull": True},
        {"attrs__k": "v"},
        {"attrs__j": "w"},
    ]
    check([chain([("filter", c)], terminal) for c in cases + cases[::-1]])


def test_hstore_values_are_text_or_none():
    check([chain([("filter", {"attrs__k": v})], "values") for v in ("v", None, 1, "1", "v")])


@pytest.mark.parametrize("terminal", TERMINALS)
def test_ordering_slicing_and_deferral(terminal):
    check(
        [
            chain([("order_by", ("tags", "pk"))], terminal, (0, 3)),
            chain(
                [("order_by", ("-name", "pk")), ("only", ("tags", "attrs"))], terminal, (1, None)
            ),
            chain([("defer", ("nums",)), ("filter", {"tags__len": 1})], terminal),
            chain([("only", ("name",)), ("exclude", {"tags__contains": ["a"]})], terminal),
        ]
    )


def test_null_vs_empty_arrays_keep_their_identity():
    out = []
    for terminal in ("values", "vlist"):
        out += [
            chain([("filter", {"nums__isnull": b}), ("order_by", ("pk",))], terminal)
            for b in (True, False, True)
        ]
    check(out)


@pytest.mark.parametrize("terminal", ["list", "count", "exists", "values"])
@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("field", ["span", "days"])
def test_range_contains_a_date_or_a_range(field, flip, terminal):
    """`contains` casts a date in its SQL, but not a range: each must fill its own shape."""
    dates = DATES if field == "days" else TIMES
    ranges = DAYS if field == "days" else SPANS
    a, b = (ranges, dates) if flip else (dates, ranges)
    values = [a[0], a[1], a[0], b[0], b[1], b[0], a[1]]
    check([chain([("filter", {f"{field}__contains": v})], terminal) for v in values])
