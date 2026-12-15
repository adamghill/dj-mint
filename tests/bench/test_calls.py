"""Deterministic performance gates: Python call *counts*, not times.

Counts are identical run to run and machine to machine (for one Python/Django version), so
unlike the timing benchmarks these can be hard CI failures with no tolerance for noise:

- per-row Python calls (the slope): the Rust hydration loop must not call back into Python
  per row. Model-returning paths keep exactly Django's own per-instance teardown cost
  (`ModelState.__del__` + its `fields_cache` descriptor, 2 frames per instance - unavoidable
  without changing `_state.__dict__`); values()/values_list() must have none.
- fixed per-query Python calls (the intercept): never more than stock, and within a ceiling
  ratio of it, so a change that quietly adds work to every query shows up here.

Ceilings are the measured ratio plus ~0.1 headroom; tighten them when you make things faster
(a ratio that drops well below its ceiling is a hint to lower it so it protects the gain).
Run `python tests/bench/scaling.py` for the matching wall-clock picture.
"""

import gc
from functools import partial

import pytest
from calls import count_calls, fit_calls
from django.db import connection
from scaling import fixed_workloads, sized_workloads

import dj_mint

# python frames per row, mint (measured: list 2.03, select_related 4.03, iterator 3.0, only 2.03)
PER_ROW_CEILING = {
    "list": 2.5,
    "select_related": 4.5,
    "iterator": 3.5,
    "only": 2.5,
    "values": 0.1,
    "values_list": 0.1,
}

# mint frames / stock frames of the fixed (per-query) part (measured ratio in the comment)
FIXED_RATIO_CEILING = {
    "list": 0.35,  # .24
    "select_related": 0.30,  # .18
    "values": 0.42,  # .32
    "values_list": 0.46,  # .36
    "iterator": 0.35,  # .24
    "only": 0.70,  # .59 (only() is not a lazy op yet)
}
# Postgres: iterator() declares a server-side cursor in both implementations, and stock's
# values_list conversion plan is costlier there, so the ratios differ per vendor.
POSTGRES_FIXED_RATIO_CEILING = {"iterator": 0.72, "values_list": 0.57}  # measured .62 / .47
QUERY_RATIO_CEILING = {
    "get_pk": 0.42,  # .32 (get() stays lazy: filter -> order_by() -> [:21])
    "filter_first": 0.34,  # .24
    "filter_list_small": 0.40,  # .30
    "count": 0.37,  # .27
    "exists": 0.49,  # .39
    "join_filter": 0.36,  # .26
}


def under(which, fn):
    (dj_mint.install if which == "mint" else dj_mint.uninstall)()
    try:
        return fn()
    finally:
        dj_mint.uninstall()


def steady_state_counts(fn):
    # Four warm-up calls: with second-sight admission a shape fills on its 2nd use and a
    # count()/exists() capture settles its verdict on the 3rd, so the 3rd call is not steady.
    for _ in range(4):
        fn()
    return count_calls(fn)


@pytest.fixture(scope="module")
def fits(data):
    return {
        name: {which: under(which, partial(fit_calls, make)) for which in ("stock", "mint")}
        for name, make in sized_workloads().items()
    }


@pytest.fixture(scope="module")
def fixed(data):
    return {
        name: {which: under(which, partial(steady_state_counts, fn)) for which in ("stock", "mint")}
        for name, fn in fixed_workloads().items()
    }


@pytest.mark.parametrize("name", PER_ROW_CEILING)
def test_per_row_python_calls(fits, name):
    mint, stock = fits[name]["mint"], fits[name]["stock"]
    assert mint["py_b"] <= PER_ROW_CEILING[name], (
        f"{name}: {mint['py_b']:.2f} Python frames per row"
    )
    assert mint["py_b"] < stock["py_b"] or stock["py_b"] < 0.1  # never worse per row than stock


def test_values_paths_have_no_per_row_c_calls_either(fits):
    for name in ("values", "values_list"):
        assert fits[name]["mint"]["c_b"] < 0.1, name


def test_stock_baseline_is_what_we_think(fits):
    """If stock stopped calling Python per row (a Django change), the comparisons above would be
    vacuous - fail loudly so the ceilings get re-derived."""
    assert fits["list"]["stock"]["py_b"] > 8
    assert fits["select_related"]["stock"]["py_b"] > 15


@pytest.mark.parametrize("name", FIXED_RATIO_CEILING)
def test_fixed_cost_per_query_sized(fits, name):
    mint, stock = fits[name]["mint"]["py_a"], fits[name]["stock"]["py_a"]
    assert mint <= stock, f"{name}: mint {mint:.0f} frames > stock {stock:.0f}"
    ceiling = FIXED_RATIO_CEILING[name]
    if connection.vendor == "postgresql":
        ceiling = POSTGRES_FIXED_RATIO_CEILING.get(name, ceiling)
    assert mint / stock <= ceiling, f"{name}: ratio {mint / stock:.2f} ({mint:.0f}/{stock:.0f})"


@pytest.mark.parametrize("name", QUERY_RATIO_CEILING)
def test_fixed_cost_per_query_small_reads(fixed, name):
    (mint_py, _), (stock_py, _) = fixed[name]["mint"], fixed[name]["stock"]
    assert mint_py <= stock_py, f"{name}: mint {mint_py} frames > stock {stock_py}"
    assert mint_py / stock_py <= QUERY_RATIO_CEILING[name], (
        f"{name}: ratio {mint_py / stock_py:.2f} ({mint_py}/{stock_py})"
    )


def test_counts_are_reproducible(data):
    """The point of counting: the same workload counts the same, run after run."""
    make = sized_workloads()["list"]
    runs = {under("mint", partial(fit_calls, make))["py_a"] for _ in range(3)}
    assert len(runs) == 1, runs


def test_measurements_run_with_the_garbage_collector_off():
    seen = []
    count_calls(lambda: seen.append(gc.isenabled()))
    assert seen == [False]
    assert gc.isenabled()
