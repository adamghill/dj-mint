# 0004. Cache Django's compiled SQL by query shape; verify params on fill

Status: Accepted · 2026-12-09 · [`af78795`](https://github.com/adamghill/dj-mint/commit/af78795), [`2e77fbb`](https://github.com/adamghill/dj-mint/commit/2e77fbb), [`1045a00`](https://github.com/adamghill/dj-mint/commit/1045a00)

## Context
Apps run the same query shape on every request with different values (`filter(pk=x)`), and
each call builds and compiles a fresh `Query` (~40-80µs). djox's "fast lane" showed that keying
compiled SQL by structure avoids that.

## Decision
- **Key = structure, not identity:** the where tree as (lookup class, column, detail) leaves,
  selected columns, deferrals, joins, ordering, limits. Values enter the key only where they
  change the SQL (`isnull` polarity, deduplicated `IN` arity, boolean rhs). Keys must be exact
  ([0005](0005-exact-keys.md)).
- **SQL always comes from Django:** on a miss the real `as_sql()` output is stored.
- **Params are re-derived per call** with each leaf's `process_rhs()`, the call `as_sql()`
  makes. On fill they are compared, type-strict, with Django's own; a mismatch marks the shape
  `LEFT_TO_DJANGO` for good.
- Only provably empty shapes (`in=[]`, `[n:n]`) may cache an empty result.
- Bounded cache, cleared on `setting_changed` ([0014](0014-caches-hold-no-request-data.md)). Filled on second use ([0009](0009-second-sight-admission.md)).

## Later fixes that shaped this
Django's own suite found keys missing an input: `extra()` state, the base alias that
`setup_query()` creates (`2e77fbb`); joins with a custom ON clause (#10); join conditions in
`count()`/`exists()` keys (#17); alias refcounts (#18). See [0005](0005-exact-keys.md).

## Consequences
- First-use verification only checks the first values seen for a shape; the differential
  fuzzer catches memos that conflate values ([0015](0015-test-against-stock.md)).
- `get(pk)` 89µs stock → 21µs (SQLite, #12).
