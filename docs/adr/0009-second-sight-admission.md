# 0009. Fill a shape on its second use

Status: Accepted · 2026-12-13 · [`7bef7f5`](https://github.com/adamghill/dj-mint/commit/7bef7f5) ([#14](https://github.com/adamghill/dj-mint/pull/14))

## Context
Filling a cache entry (compile, re-derive and verify params, detach the compiler) costs more
than stock's own compile, ~0.6x stock. Shapes used once (a new pagination offset, a one-off
report, more distinct shapes than the cache holds) ran slower than stock and evicted hot ones.

## Decision
- A bounded keys-only `SeenSet` lets a shape's first sight run the plain path; it fills on the
  second sight. The lazy layer's first sight compiles without walking a shape
  (`shape.plain_compile()`), and first-sight `count()`/`exists()` run plain stock.
- `cache.set_admission(second_sight=False)` restores first-use filling.
- `tests/unit` runs with first-use admission ([0015](0015-test-against-stock.md)).

## Consequences
- One-off slices 0.62x → 0.93-0.96x stock; hot shapes unchanged (1.2-4x).
- A shape's first sight ~0.9-1.0x, its fill ~0.6x; it pays back after about 3 uses.
- Speed gates warm each form four times so they measure steady state (#21).
- Eviction order stopped mattering: the cost was the fill on a miss.

## Alternatives considered
- Drop the fill-time verification to make fills cheap: rejected. It is what catches a shape
  whose params the whitelist didn't foresee.
- Second-chance eviction for the shape cache: deferred, then moot after admission.
