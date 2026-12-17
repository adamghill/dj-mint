# 0015. Tests compare against stock; bugs are pinned and mutation-checked

Status: Accepted · 2026-12-10/13 · [`56fe9b9`](https://github.com/adamghill/dj-mint/commit/56fe9b9), [`da71102`](https://github.com/adamghill/dj-mint/commit/da71102), [`7bef7f5`](https://github.com/adamghill/dj-mint/commit/7bef7f5) ([#14](https://github.com/adamghill/dj-mint/pull/14))

## Context
dj-mint's failures are silent: wrong rows from a cache that guessed wrong, usually only after a
specific sequence of warm-cache queries, often only on one backend.

## Decision
- **Reference is stock:** tests compare with `with stock():` (`helpers.assert_same_as_stock`),
  not hand-written expectations: rows, SQL, query counts, errors, instance state.
- **Differential fuzzer** (`test_fuzz.py`, seeded + hypothesis) over three targets, on SQLite
  and Postgres. A mismatch is forgiven only when stock disagrees with itself on a rerun.
- **Pin and mutation-check:** each bug found becomes its own test; reintroduce the bug and
  confirm the test fails.
- **Django's own suite** under dj-mint (`just test-django-suite`) before merging any lazy-layer
  or shape-cache change; it has found bugs the rest missed.
- **Matrix:** Python 3.11-3.14 × Django 5.2/6.0/6.1 (`nox`).
- **`tests/unit` uses first-use admission:** under second sight ([0009](0009-second-sight-admission.md)) the fuzzer caught 11 of
  25 planted memo bugs instead of 25. Second sight has its own tests.
- Before merging a cache-key change: ~25 thorough Postgres fuzz rounds (a key bug showed up in
  1 run of 10-17).

## Consequences
- Bench models index the columns benches filter on, so benches measure mint, not table scans;
  every test still compares both sides on the same database (#5).
