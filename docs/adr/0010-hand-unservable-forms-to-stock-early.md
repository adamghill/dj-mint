# 0010. Hand forms mint can never serve to stock as early as possible

Status: Accepted · 2026-12-12 · [`8701c61`](https://github.com/adamghill/dj-mint/commit/8701c61) ([#11](https://github.com/adamghill/dj-mint/pull/11)), [`88320a2`](https://github.com/adamghill/dj-mint/commit/88320a2) ([#10](https://github.com/adamghill/dj-mint/pull/10)), [`5b2c5fb`](https://github.com/adamghill/dj-mint/commit/5b2c5fb) ([#8](https://github.com/adamghill/dj-mint/pull/8))

## Context
A chain that will end up on stock anyway still paid for recording and shape building first,
so it ran slower than stock: `annotate(Subquery(...))` 1.19x, `FETCH_PEERS` reads up to 1.23x.

## Decision
Detect what can never be cached at the point it's added, and go to stock there:
- **Subqueries** (`Subquery`, `Exists`, `OuterRef`, a queryset as a value) in
  annotate/alias/filter/exclude. Detection is `isinstance`-only, so it never probes a
  `LazyQuerySet`; a miss only costs the old detour, never a wrong result.
- **Joins with a custom ON clause** (`get_extra_restriction()`: GenericRelation content types,
  custom ForeignObjects): `join_spec()` keys only the columns, so `shape.plain_joins()` refuses
  them. Found by Django's suite as a wrong-rows bug (`foreign_object.test_empty_join`).
- **`count()`/`exists()` on a distinct chain**: their keys omit DISTINCT.
- **`FETCH_PEERS` with `select_related()`**: stock keeps one peer list per relation ([0012](0012-fetch-modes.md)).
- A `filter()` on a base that can't record goes to stock before resolving its kwargs.

## Consequences
- Those forms run at 1.00-1.03x stock, gated in `tests/bench/test_forms.py`.
- Plain `annotate()` pays a few more calls for the check; still ~3x faster than stock.
