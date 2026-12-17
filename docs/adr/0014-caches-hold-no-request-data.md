# 0014. Global caches are bounded and hold no request data

Status: Accepted · 2026-12-11 · [`1045a00`](https://github.com/adamghill/dj-mint/commit/1045a00), [`be93680`](https://github.com/adamghill/dj-mint/commit/be93680) ([#12](https://github.com/adamghill/dj-mint/pull/12))

## Context
Process-wide caches outlive requests. Storing the real compiler kept where trees, params and
literals alive and created a `Query` ↔ compiler reference cycle that Django's
`test_select_related_memory_leak` flags.

## Decision
- `SHAPE_CACHE` entries and `query._dj_mint_compile` hold `execute.detach_compiler(compiler)`:
  select layout, `klass_info`, `col_count`; no where tree, params or literals.
- Anything hung on a `Query` reduces to `None` when pickled or deep-copied.
- Every cache is a `ShapeCache`: bounded via `put()` (evicts the oldest tenth); writers take
  `.lock`, reads stay lock-free. Never `d[k] = v` or `clear()` on overflow.
- Value-keyed memos map content to results, so they hold literals until evicted; they are
  bounded and `cache.set_limits(memos=0)` turns them off.
- New caches get a case in `tests/unit/test_retention.py`.

## Later fixes that shaped this
`_LEAF_MEMO`'s unresolved marker bypassed `put()` (unbounded, racy), and `_PREFIX_MEMO` was a
plain dict keyed by `==` (#12).
