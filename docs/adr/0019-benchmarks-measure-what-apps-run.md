# 0019. Benchmarks measure what an app runs, and show their noise

Status: Accepted · 2026-12-13/14 · [`c3e61df`](https://github.com/adamghill/dj-mint/commit/c3e61df) ([#5](https://github.com/adamghill/dj-mint/pull/5)), [`243ce27`](https://github.com/adamghill/dj-mint/commit/243ce27) ([#20](https://github.com/adamghill/dj-mint/pull/20))

## Context
`django_orm_bench.py`'s dj-mint column wired iterables by hand, so the lazy layer and shape
cache were never in it (1.3x where `install()` gives 3.3x). `count()` looked slower than stock
because it always counted the whole 10,000-row table, so its column was database noise, repeated
in all 48 blocks.

## Decision
- dj-mint columns run the same calls as the stock columns under `dj_mint.install()`. The old
  hand-wired variants stay under `--verbose`, labelled by class.
- A legend printed once; "~" marks a ratio whose per-round values fall on both sides of 1.0.
- `count()`/`exists()` in one table, timed once per workload, with the rows counted.
- A summary grid (workload × `--rows`) at the end.
- Bench models index the columns they filter on (#5).
- On Postgres, swap run order before believing a regression: psycopg prepares a statement after
  5 runs, and whichever side runs second inherits the plan.
