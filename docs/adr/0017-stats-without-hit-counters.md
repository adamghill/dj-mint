# 0017. Runtime switches, and `stats()` without hit counters

Status: Accepted · 2026-12-11 · [`4a65b2c`](https://github.com/adamghill/dj-mint/commit/4a65b2c)

## Context
Operators need a way to turn dj-mint off and to see whether it's helping, without slowing the
query path.

## Decision
- `DJ_MINT = {"ENABLED": False}` makes the app a no-op; `{"LAZY": False}` drops only the lazy
  layer.
- `dj_mint.stats()` reports cache sizes and fallback counts (`shapes_fallback`,
  `lazy_fallback`), read without touching the query path.
- No hit counters: a counter on every query costs more than it tells.
