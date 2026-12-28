# 0006. Lazy querysets: record ops instead of building a Query

Status: Accepted · 2026-12-10 · [`ebce17a`](https://github.com/adamghill/dj-mint/commit/ebce17a), [`911af55`](https://github.com/adamghill/dj-mint/commit/911af55), [`d686e79`](https://github.com/adamghill/dj-mint/commit/d686e79), [`6013d42`](https://github.com/adamghill/dj-mint/commit/6013d42)

## Context
Even with the shape cache ([0004](0004-shape-cache-sql-from-django.md)), each `filter()`/`order_by()`/slice clones and builds a
`Query` (~19µs for a typical chain) before the cache is consulted.

## Decision
- Whitelisted methods (filter, exclude, order_by, reverse, slices, values/values_list,
  select_related, annotate/alias, distinct without fields, only/defer, prefetch_related) record
  ops on a `LazyQuerySet`. Evaluation maps the ops straight to a shape-cache key, so a hit never
  builds a `Query`.
- This reimplements parts of Django's `names_to_path`, `trim_joins` and `JoinPromoter`.
- On a miss the ops are replayed onto a real queryset, and the lazy shape must equal Django's
  `query_shape()` and its params Django's. A mismatch puts the chain in `_LAZY_LEFT` and stock
  serves it from then on.
- Bases with state the lazy key can't see (extra, subquery annotations, locks, ...) never go
  lazy (`_lazy_class_for`).
- Anything else realizes a real `Query`; writes go to stock ([0008](0008-writes-are-stock.md)).

## Consequences
- Construction 18.7 → 6.8µs, `count()` 99 → 24µs at the time (`ebce17a`).
- A chain that falls back pays recording plus replay: `filter().update()`/`delete()` stay
  ~1.1x stock. This is a floor of the design; `filter()` can't know a write follows.
- A chain that never verifies is silent, not wrong; only realization spies notice it.
- The reimplemented internals must be re-audited on every Django release (AGENTS.md).
