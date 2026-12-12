"""The measuring tools themselves: fit(), the --compare gates, callgrind output parsing.

No timing assertions here (those would be flaky); these check the arithmetic the benchmarks
rely on, with synthetic inputs, plus a smoke run of scaling.py's real code path.
"""

import instructions
import pytest
import scaling


def test_fit_recovers_intercept_and_slope_exactly():
    pts = {n: 50e-6 + 2e-6 * n for n in (1, 10, 100, 1000, 10000)}
    a, b, r2 = scaling.fit(pts)
    assert a == pytest.approx(50e-6, rel=1e-9)
    assert b == pytest.approx(2e-6, rel=1e-9)
    assert r2 == pytest.approx(1.0)


def test_fit_weights_small_sizes_so_the_intercept_is_not_drowned():
    """A 1% wobble on the 10k point must not move the intercept the way unweighted least squares
    would (there it dominates every residual)."""
    exact = {n: 50e-6 + 2e-6 * n for n in (1, 10, 100, 1000, 10000)}
    noisy = {**exact, 10000: exact[10000] * 1.01}
    a, _b, _r2 = scaling.fit(noisy)
    assert a == pytest.approx(50e-6, rel=0.1)


def test_break_even():
    entry = {"stock": {"a_us": 50, "b_us": 3.0}, "mint": {"a_us": 80, "b_us": 1.0}}
    assert scaling.break_even(entry) == pytest.approx(15)  # 30 us extra fixed / 2 us saved per row
    assert (
        scaling.break_even({"stock": {"a_us": 80, "b_us": 3.0}, "mint": {"a_us": 50, "b_us": 1.0}})
        is None
    )


def results(a, b, fixed):
    return {
        "sized": {"list": {"mint": {"a_us": a, "b_us": b}, "stock": {"a_us": 100, "b_us": 4}}},
        "fixed": {"get_pk": {"mint": {"us": fixed}, "stock": {"us": 90}}},
    }


def test_compare_flags_only_regressions_beyond_tolerance():
    old = results(30, 1.5, 80)
    assert scaling.compare(old, results(31, 1.55, 82), 0.15) == []
    assert scaling.compare(old, results(20, 1.0, 50), 0.15) == []  # faster is fine
    bad = scaling.compare(old, results(30, 2.5, 120), 0.15)
    assert len(bad) == 2 and any("per-row" in m for m in bad) and any("get_pk" in m for m in bad)


def test_quick_run_produces_every_workload():
    got = scaling.collect(sizes=(1, 10), min_time=0.002, rounds=1)
    assert set(got["sized"]) == set(scaling.sized_workloads())
    assert set(got["fixed"]) == set(scaling.fixed_workloads())
    for entry in got["sized"].values():
        assert entry["mint"]["points_us"].keys() == {"1", "10"}
    assert "list" in scaling.render({**got, "meta": {}})


CALLGRIND_STDERR = """\
==4242== Callgrind, a call-graph generating cache profiler
==4242== Command: python tests/bench/instructions.py --child mint list 100 20
==4242==
==4242== Events    : Ir
==4242== Collected : 1234567890
==4242==
==4242== I   refs:      1,234,567,890
"""


def test_parse_callgrind_summary():
    assert instructions.parse_collected(CALLGRIND_STDERR) == 1_234_567_890
    with pytest.raises(ValueError, match="Collected"):
        instructions.parse_collected("==1== nothing useful")


def test_per_call_cancels_startup_cost():
    startup, each = 900_000_000, 250_000
    small = startup + each * instructions.R1
    large = startup + each * instructions.R2
    assert instructions.per_call(small, large) == pytest.approx(each)


def test_instruction_compare_uses_the_ratio():
    old = {"workloads": {"list": {"ratio": 0.50}}}
    assert instructions.compare(old, {"workloads": {"list": {"ratio": 0.505}}}, 0.02) == []
    assert instructions.compare(old, {"workloads": {"list": {"ratio": 0.53}}}, 0.02)


def test_reliable_flags_deltas_inside_the_noise():
    startup = 900_000_000
    assert instructions.reliable(startup, startup + 1_000, startup + 100_000_000)
    assert not instructions.reliable(
        startup, startup + 40_000_000, startup + 10_000_000
    )  # noise > delta
    assert not instructions.reliable(
        startup, startup, startup - 5
    )  # negative delta (seen for real)


def test_instruction_compare_ignores_noisy_measurements():
    old = {"workloads": {"list": {"ratio": 0.50, "reliable": True}}}
    noisy = {"workloads": {"list": {"ratio": 0.90, "reliable": False}}}
    assert instructions.compare(old, noisy, 0.02) == []
