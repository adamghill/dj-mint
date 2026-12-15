# 0005. Cache keys are exact and contain everything that changes the SQL or params

Status: Accepted · 2026-12-11/14 · `1045a00`, `c889c4d` (#17), `7de4c09` (#18), `08265db` (#22)

## Context
A cache key that is too broad serves another query's SQL: wrong rows, silently. One that is too
narrow only costs a compile.

## Decision
- **Values are keyed by `(type, repr)`** (`lazy._param_vkey`), never by `==`/hash:
  `1 == 1.0 == True`, `Decimal("1") == Decimal("1.0")`, `0.0 == -0.0`, yet they prepare to
  different params. Expressions by `_exact_expr_key`, never by `Expression.__eq__`.
- **Classify values after `get_prep_value()`**, never raw: Django dedupes `IN` values and decides
  `bool`-ness after prep.
- **Never put a sentinel for "can't key this" in a key**: all unkeyable values would share one
  slot. Don't memoize them.
- **Don't slice a shape for a key** without asking what the dropped positions decide. When in
  doubt, key the whole shape (sliced `count()`, annotated `count()`/`exists()` in 0013).
- Fixes only ever make keys stricter.

## Later fixes that shaped this
- `Value(1)`/`Value(1.0)`/`Value(True)` shared an annotation params memo (`1045a00`).
- A self-relation's `parent`/`children` joins have the same where tree and alias names; the
  `count()`/`exists()` keys dropped the join conditions, so one served the other's SQL (#17).
- An alias in `alias_map` isn't a JOIN unless its refcount is > 0; masked annotations and
  `count()`'s dropped annotation hold refcounts, so they are keyed (#18).

## Consequences
Each key bug found is pinned as its own test and mutation-checked (0015).
