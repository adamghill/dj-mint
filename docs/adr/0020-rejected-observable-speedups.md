# 0020. Speedups rejected because they're observable, unsafe or worth nothing

Status: Rejected · 2026-12-12/13

## Decision
Each of these was measured and turned down:
- **Skip SQLite's `%s` → `?` conversion** (~2.5µs/query): captured and debug SQL would differ
  from stock's.
- **Drop the final empty `fetchmany()`:** fetch timing and calls would differ; little saving.
- **Look up `cursor.fetchmany` once per query** (~0.003µs/row): Django's
  `CursorWrapper.__getattr__` runs per lookup, which a wrapper or mock can see (#13).
- **Share one clean base queryset between managers:** `_realize()` with no ops returns the base
  and writes onto it, so another chain could see the change (#12).
- **Cache conversion plans for annotation columns:** the cached path doesn't build them per
  query; nothing to win (#11).
- **Create `fields_cache` exactly when stock does:** a dict per row for a difference nothing
  can see ([0007](0007-code-must-not-be-able-to-tell.md)).
- **Drop fill-time verification** ([0009](0009-second-sight-admission.md)), **send `select_for_update()` or every `count()` to
  stock** ([0008](0008-writes-are-stock.md), [0013](0013-annotated-count-exists.md)), **a write fast path** ([0008](0008-writes-are-stock.md)).
