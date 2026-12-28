"""Differential fuzzing: random queryset chains must give the same rows and the same SQL under
dj_mint as under stock Django, with the shape/params caches warm across chains.

- test_seeded_chains: deterministic, fast; the regression net.
- test_hypothesis_chains: hypothesis explores (and shrinks) batches of chains; more examples
  via HYPOTHESIS_PROFILE=thorough.
- test_equal_values_*: the specific bug class the fuzzer found (values that compare equal but
  prepare differently shared one params-memo slot).
"""

import datetime as dt
import os
import random
from decimal import Decimal
from uuid import UUID

import pytest

from dj_mint.cache import set_admission
from dj_mint.lazy.keys import _param_vkey
from fuzz_helpers import (
    SLICES,
    TARGETS,
    TERMINALS,
    ZONES,
    create_rows,
    differential,
    on_custom_queryset,
    random_chain,
    random_filter,
    random_filter_like,
    random_q,
    run,
)
from helpers import stock
from testapp.models import Book


@pytest.fixture(scope="module", autouse=True)
def fuzz_rows():
    cleanup = create_rows()
    yield
    cleanup()


def report(bad):
    return "\n".join(f"{c}\n  mint : {m}\n  stock: {s}" for c, m, s in bad[:5])


@pytest.mark.parametrize("target", sorted(TARGETS))
@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_seeded_chains(seed, target):
    rnd = random.Random(seed)
    bad = differential([random_chain(rnd, target) for _ in range(1500)])
    assert not bad, f"{len(bad)} mismatches\n{report(bad)}"


@pytest.mark.parametrize("target", sorted(TARGETS))
@pytest.mark.parametrize("seed", [5, 6])
def test_seeded_chains_second_sight(seed, target):
    """Production's admission (cache.SeenSet): a shape's first run is plain, its second fills.
    The rest of this module runs with first-use fills (conftest), which is what its sequences
    were mutation-checked against; this sweep covers the plain -> fill -> hit interplay."""
    set_admission(second_sight=True)
    rnd = random.Random(seed)
    bad = differential([random_chain(rnd, target) for _ in range(1500)])
    assert not bad, f"{len(bad)} mismatches\n{report(bad)}"


@pytest.mark.parametrize("target", sorted(TARGETS))
@pytest.mark.parametrize(("seed", "second_sight"), [(7, False), (8, True)])
def test_seeded_chains_on_a_custom_queryset(seed, second_sight, target):
    """A project's QuerySet class shares its caches with Django's: mix chains on both."""
    set_admission(second_sight=second_sight)
    rnd = random.Random(seed)
    chains = [random_chain(rnd, target) for _ in range(1500)]
    bad = differential([on_custom_queryset(c) if i % 3 else c for i, c in enumerate(chains)])
    assert not bad, f"{len(bad)} mismatches\n{report(bad)}"


# --- the bug class, pinned ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (1, 1.0),
        (1.0, 1),
        (1, True),
        (Decimal("1"), Decimal("1.0")),
        (Decimal("1.0"), 1.0),
        (0.0, -0.0),
    ],
)
def test_equal_values_do_not_share_params(first, second):
    """filter(title=1) then filter(title=1.0) must hit different rows ('1' vs '1.0')."""

    def seq():
        return [
            list(Book.objects.filter(title=v).values_list("pk", flat=True)) for v in (first, second)
        ]

    got = seq()
    with stock():
        assert got == seq()


@pytest.mark.parametrize("terminal", ["list", "count", "exists", "iterator", "vlist"])
def test_equal_values_across_terminals(terminal):
    chains = [([("filter", {"title": v})], None, terminal) for v in (1, 1.0, Decimal("1.0"), 1.0)]
    bad = differential(chains)
    assert not bad, report(bad)


def test_param_vkey_distinguishes_equal_values():
    keys = [_param_vkey(v) for v in (1, 1.0, True, Decimal("1"), Decimal("1.0"), "1", 0.0, -0.0)]
    assert len(set(keys)) == len(keys)
    assert _param_vkey([1, 2]) != _param_vkey([1.0, 2.0])
    with pytest.raises(TypeError):
        _param_vkey({"a": 1})  # unkeyable -> the memo skips it


def test_run_helper_reports_exceptions_by_type():
    out, sql = run(([("filter", {"pages": "abc"})], None, "list"))
    assert out[0] == "EXC" and sql == []


# --- hypothesis -----------------------------------------------------------------------------

hypothesis = pytest.importorskip("hypothesis")
st = pytest.importorskip("hypothesis.strategies")


@st.composite
def chain_strategy(draw):
    """A chain over a random target. Randomness comes from a drawn seed fed to the same
    generator the seeded tests use (so both explore the same space), while hypothesis still
    shrinks the seed, the step count and the slice/terminal choices."""
    target_name = draw(st.sampled_from(sorted(TARGETS)))
    seed = draw(st.integers(0, 2**32 - 1))
    chain = random_chain(random.Random(seed), target_name)
    return (chain[0], draw(st.sampled_from(SLICES)), draw(st.sampled_from(TERMINALS)))


chains = chain_strategy()

_QUIET = [hypothesis.HealthCheck.function_scoped_fixture, hypothesis.HealthCheck.data_too_large]
hypothesis.settings.register_profile(
    "dj-mint", max_examples=150, deadline=None, suppress_health_check=_QUIET
)
hypothesis.settings.register_profile(
    "thorough", max_examples=3000, deadline=None, suppress_health_check=_QUIET
)
hypothesis.settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dj-mint"))


@hypothesis.given(st.lists(chains, min_size=2, max_size=6))
def test_hypothesis_chains(batch):
    """Batches, not single chains: bugs here are cross-query (one query's cached params served
    to another), so every example runs several chains back to back."""
    bad = differential(batch)
    assert not bad, report(bad)


@pytest.mark.parametrize(
    "batches",
    [
        # Django dedupes IN values AFTER get_prep_value(): 0 and 0.0 are two placeholders on a
        # CharField ("0", "0.0") but one value raw. The shape key counted raw values, so a cached
        # `IN (%s)` was paired with two params (or the reverse): "Incorrect number of bindings".
        [[0], [0, 0.0], [0], [0.0, 0]],
        [[1, True], [1, 2], [True, 1, "1"], [1]],
        [["1", "01"], ["1"], [1, "1"]],  # IntegerField side: "1" and "01" are both 1
    ],
)
@pytest.mark.parametrize("field", ["title", "pages", "author__name"])
@pytest.mark.parametrize("terminal", ["list", "count", "vlist"])
def test_in_lookup_dedupes_prepared_values(batches, field, terminal):
    chains = [([("filter", {f"{field}__in": values})], None, terminal) for values in batches]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize(
    ("field", "batches"),
    [
        (
            "price",
            [[Decimal("1.5")], [Decimal("1.5"), 1.5], [1.5, Decimal("1.50"), "1.50"], [2, 2.0]],
        ),
        (
            "code",
            [[UUID(int=2)], [UUID(int=2), str(UUID(int=2))], [str(UUID(int=2)), UUID(int=2).hex]],
        ),
        ("ratio", [[0.0], [0.0, -0.0], [0, 0.0, False], [1, True, 1.0]]),
        ("slug", [["g1"], ["g1", "g1"], ["g1", 1], [1, "1"]]),
    ],
)
def test_in_lookup_on_typed_columns(field, batches):
    chains = [
        ([("target", "gadget"), ("filter", {f"{field}__in": values})], None, terminal)
        for values in batches
        for terminal in ("list", "count")
    ]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize("zone", ZONES)
def test_timezone_changes_do_not_leak_between_chains(zone):
    """__date/__hour and aware datetimes depend on the *current* timezone: a cached shape or
    param computed under one zone must not be reused under another."""
    base = [("target", "gadget"), ("filter", {"made__date": dt.date(2024, 1, 3)})]
    other = [("target", "gadget"), ("filter", {"made__hour": 9}), ("tz", zone)]
    chains = [
        (base, None, "list"),
        ((other[:2] + [("tz", zone)]), None, "list"),
        ((base + [("tz", zone)]), None, "list"),
        ((base + [("tz", "UTC")]), None, "count"),
        ((other), None, "values"),
        (base, None, "list"),
    ]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize("use_tz", [True, False])
def test_use_tz_toggle_mid_process(use_tz):
    """Flipping USE_TZ between queries (setting_changed) must invalidate plans/shapes."""
    from django.test import override_settings

    chain = (
        [
            ("target", "gadget"),
            ("filter", {"made__gt": dt.datetime(2024, 1, 2, 12, tzinfo=dt.UTC)}),
        ],
        None,
        "values",
    )
    warm = run(chain)
    with override_settings(USE_TZ=use_tz):
        flipped = run(chain)
        with stock():
            expected = run(chain)
    assert flipped == expected
    assert run(chain) == warm  # and back


def test_q_trees_share_shapes_only_when_identical():
    rnd = random.Random(99)
    target = TARGETS["gadget"]
    qs = [("q", random_q(rnd, target)) for _ in range(300)]
    batch = [([("target", "gadget"), q], None, "list") for q in qs]
    bad = differential(batch)
    assert not bad, report(bad)


def test_random_filter_covers_every_declared_option():
    """Guard against a mistyped path/lookup silently turning a field into 'always FieldError'."""
    rnd = random.Random(0)
    broken = []
    for name, target in TARGETS.items():
        for key, _path, _kind in target.options():
            chain = [("target", name), ("filter", {key: random_filter(rnd, target)[1]})]
            out, _sql = run((chain, (0, 1), "list"))
            if isinstance(out, tuple) and out[:2] == ("EXC", "FieldError"):
                broken.append(f"{name}:{key}")
    assert not broken, broken


def test_equal_annotation_literals_do_not_share_params():
    """Value(1.0) / Value(True) are `==` expressions (Expression.__eq__ compares `identity`) but
    render different select-clause params (`1.0` vs `true`). The annotation params memo was keyed
    on the expression object, so a later spelling was served the first one's params. Found on
    Postgres by the wide fuzzer (minimised to exactly these three chains, in this order)."""
    chains = [
        ([("tz", "UTC"), ("annotate", "lit_float")], None, "iterator"),
        (
            [
                ("tz", "Asia/Tokyo"),
                ("annotate", "lit_true"),
                ("select_related", ("author",)),
                ("exclude", {"author__name__isnull": True}),
            ],
            None,
            "iterator",
        ),
        ([("annotate", "lit_float"), ("tz", "Asia/Tokyo")], None, "iterator"),
    ]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize("terminal", ["iterator", "list", "values"])
def test_equal_annotation_literals_in_every_order(terminal):
    names = ["lit_float", "lit_true", "lit_int", "lit_dec", "lit_str", "lit_float", "lit_true"]
    for order in (names, names[::-1], names[2:] + names[:2]):
        bad = differential([([("annotate", n)], None, terminal) for n in order])
        assert not bad, report(bad)


def test_exact_expr_key_distinguishes_equal_literals():
    from decimal import Decimal as D

    from django.db.models import F, Value

    from dj_mint.lazy.keys import _exact_expr_key

    exprs = [Value(1), Value(1.0), Value(True), Value(D(1)), Value(D("1.0")), Value("1")]
    assert len({_exact_expr_key(e) for e in exprs}) == len(exprs)
    assert _exact_expr_key(F("pages") + 1) == _exact_expr_key(F("pages") + 1)
    assert _exact_expr_key(F("pages") + 1) != _exact_expr_key(F("pages") + 1.0)


# --- annotations, subqueries, windows, FilteredRelation, JSON ---------------------------------

_ANN_CASES = [
    (name, ann, lookup, pool)
    for name, target in sorted(TARGETS.items())
    if target.ann_filters
    for ann, (lookup, pool) in sorted(target.ann_filters.items())
    if name != "pgthing"
]


@pytest.mark.parametrize(("target", "ann", "lookup", "pool"), _ANN_CASES)
def test_filter_on_every_annotation_value(target, ann, lookup, pool):
    """annotate(x=...).filter(x<lookup>=v) for every candidate v, back to back, so a shape
    cached for one spelling (1 / 1.0 / True, Decimal('1') / Decimal('1.0')) is offered the
    next - through HAVING, QUALIFY (windows) and plain WHERE-over-expression alike."""
    head = [] if target == "book" else [("target", target)]
    chains = [
        ([*head, ("annotate", ann), ("filter_ann", (ann, lookup, v))], None, terminal)
        for terminal in ("list", "count", "values")
        for v in [*pool, *pool[::-1]]
    ]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize(
    ("target", "name"),
    [(t, n) for t, tg in sorted(TARGETS.items()) for n in sorted(tg.frs)],
)
def test_filtered_relation_every_value(target, name):
    tg = TARGETS[target]
    head = [] if target == "book" else [("target", target)]
    pool = tg.frs[name][3]
    chains = [
        ([*head, ("fr", (name, v))], sl, terminal)
        for terminal in ("list", "count", "values", "iterator")
        for sl in (None, (0, 2))
        for v in [*pool, *pool[::-1]]
    ]
    # the same name with another condition's relation in between must not share a shape
    other = next((n for n in tg.frs if n != name), None)
    if other:
        chains.insert(
            len(chains) // 2, ([*head, ("fr", (other, tg.frs[other][3][0]))], None, "list")
        )
    bad = differential(chains)
    assert not bad, report(bad)


def test_filtered_relation_condition_values_are_not_conflated():
    """Two FilteredRelations over one relation whose conditions differ only in a literal."""
    from django.db.models import FilteredRelation, Q

    from testapp.models import Gadget

    def run_with(price):
        qs = Gadget.objects.annotate(
            k=FilteredRelation("children", condition=Q(children__price__gt=price))
        ).filter(k__slug__isnull=False)
        return sorted(qs.values_list("pk", flat=True))

    values = [Decimal("1.5"), 1.5, Decimal("0"), Decimal("1.50"), 3, Decimal("3.0"), 0]
    got = [run_with(v) for v in values + values[::-1]]
    with stock():
        expected = [run_with(v) for v in values + values[::-1]]
    assert got == expected


_JSON_VALUES = [1, 1.0, True, "1", None, 0, False, "x", [1], {"a": 1}]


@pytest.mark.parametrize("terminal", ["list", "count", "values", "exists"])
@pytest.mark.parametrize(
    "key", ["doc__z", "doc__bb", "doc__a__0", "doc", "doc__z__gt", "doc__bb__in", "doc__z__in"]
)
def test_json_lookups_do_not_conflate_equal_values(key, terminal):
    """JSON rhs values are encoded, so 1 / 1.0 / True / "1" are four different filters; and
    `doc=None` is JSON null while `doc__isnull=True` is SQL NULL (and key transforms differ again)."""
    if key.endswith("__in"):
        values = [[v] for v in _JSON_VALUES] + [[1, 1.0], [1.0, 1], [True, 1]]
    else:
        values = _JSON_VALUES
    chains = [([("filter", {key: v})], None, terminal) for v in [*values, *values[::-1]]]
    bad = differential(chains)
    assert not bad, report(bad)


@pytest.mark.parametrize("terminal", ["list", "count", "exists", "values"])
def test_json_containment_and_key_lookups(terminal):
    cases = [
        {"doc__contains": {"z": 1}},
        {"doc__contains": {"z": 1.0}},
        {"doc__contains": {}},
        {"doc__contained_by": {"z": 1, "bb": "x", "a": [1.5, None], "k": 1}},
        {"doc__has_key": "z"},
        {"doc__has_key": "nope"},
        {"doc__has_keys": ["z", "bb"]},
        {"doc__has_any_keys": ["q", "bb"]},
        {"doc__isnull": True},
        {"doc__isnull": False},
        {"doc__z__isnull": True},
        {"doc__bb__icontains": "X"},
        {"doc__bb__startswith": "x"},
    ]
    bad = differential([([("filter", c)], None, terminal) for c in cases + cases[::-1]])
    assert not bad, report(bad)


@pytest.mark.parametrize("target", sorted(TARGETS))
def test_in_lists_mutated_after_filter(target):
    """Every __in option of every target, with the caller rewriting the list after filter():
    stock captured it inside filter(), so the lazy chain must not see the rewrite. Each chain
    runs cold and then warm (repeated), under every terminal."""
    rnd = random.Random(7)
    tgt = TARGETS[target]
    head = [("target", target)] if target != "book" else []
    chains = []
    for key, _path, kind in tgt.options():
        if kind != "in":
            continue
        _, before = random_filter_like(rnd, tgt, key)
        _, after = random_filter_like(rnd, tgt, key)
        for terminal in ("list", "count", "exists", "values"):
            if terminal not in TERMINALS:
                continue
            chain = ([*head, ("filter_mutated", (key, before, after))], None, terminal)
            chains += [chain, chain]
    bad = differential(chains)
    assert not bad, report(bad)


def test_exact_expr_key_follows_live_lookup_state():
    """Expression keys come from constructor args only where Django's own identity does
    (Expression.identity). A Lookup's identity is its *live* lhs/rhs, which prep and
    process_rhs() change after construction: two lookups built alike but holding different
    rhs must not share a key."""
    from django.db.models import F, Sum
    from django.db.models.lookups import GreaterThan

    from dj_mint.lazy.keys import _exact_expr_key

    a, b = GreaterThan(F("pages"), 1), GreaterThan(F("pages"), 1)
    b.rhs = 2
    assert _exact_expr_key(a) != _exact_expr_key(b)
    # ...while constructor-identity expressions key by their args, distinct when they differ
    assert _exact_expr_key(Sum("pages")) == _exact_expr_key(Sum("pages"))
    assert _exact_expr_key(Sum("pages")) != _exact_expr_key(Sum("pages", distinct=True))
