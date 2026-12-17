# 0016. Speed gates count Python calls, not time

Status: Accepted · 2026-12-11/14 · [`56fe9b9`](https://github.com/adamghill/dj-mint/commit/56fe9b9), [`d731149`](https://github.com/adamghill/dj-mint/commit/d731149), [`f43fe9a`](https://github.com/adamghill/dj-mint/commit/f43fe9a) ([#6](https://github.com/adamghill/dj-mint/pull/6)), [`4c84177`](https://github.com/adamghill/dj-mint/commit/4c84177) ([#21](https://github.com/adamghill/dj-mint/pull/21))

## Context
"No call slower than stock" needs a gate that CI can run without timing noise.

## Decision
- `tests/bench/test_calls.py` and `test_forms.py` count Python frames per query and per row,
  for mint and for stock, and fail when the ratio passes a ceiling. ~45 forms, including the
  ones that fall back to stock.
- Gates go in **before** a fix, at today's ratio, so each fix has a ceiling to hold (#6).
- Garbage-collector finalizers are kept out of the count (`d731149`, #12).
- Each form is warmed four times so the gate measures steady state under second-sight
  admission (#21).
- Wall-clock is checked separately: `just bench-scaling` (fixed cost vs per-row cost), and
  callgrind instruction counts on Linux (`just bench-instructions`).

## Consequences
- Wasted work that costs time but few frames needs a spy test instead.
- CI runs the gates on SQLite only; they also pass on Postgres locally ([0018](0018-ci-runs-on-ready-prs.md)).
