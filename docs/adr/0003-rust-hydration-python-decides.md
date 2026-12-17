# 0003. Rows are built in Rust; Python decides eligibility

Status: Accepted · 2026-12-06/12 · [`4a63ffe`](https://github.com/adamghill/dj-mint/commit/4a63ffe), [`c234789`](https://github.com/adamghill/dj-mint/commit/c234789), [`c90ac69`](https://github.com/adamghill/dj-mint/commit/c90ac69), [`8ba2c07`](https://github.com/adamghill/dj-mint/commit/8ba2c07), [`fce00ab`](https://github.com/adamghill/dj-mint/commit/fce00ab), [`332cd67`](https://github.com/adamghill/dj-mint/commit/332cd67), [`53d8eb8`](https://github.com/adamghill/dj-mint/commit/53d8eb8)

## Context
Per-row cost is Python work: calling converters, creating instances, setting `__dict__` and
`_state`. Which queries are safe to speed up depends on Django's query state, which only Python
can read reliably.

## Decision
- **Split:** Python decides eligibility and builds column specs and conversion plans (cached per
  connection); Rust (PyO3 + raw CPython calls) only validates that specs are internally
  consistent, then fetches and emits rows (`ffi` → `convert` → `spec` → `emit` → `fetch`/`iter`).
- **Converters:** Django's own converters are called from Rust (as `apply_converters()` would),
  so values match stock exactly; only conversions Rust reproduces bit for bit run natively.
- **Fetching:** non-chunked reads run a native fetch loop; chunked reads (`iterator()`, server
  cursors) use a Rust `RowIter` that calls `fetchmany(chunk_size)` like stock's `cursor_iter`.
- **JSON:** parsed with serde_json into Python objects in one pass; anything serde can't
  represent exactly goes to Django's converter.
- A build with `--features abi3` gives one wheel for every Python from 3.11.

## Later fixes that shaped this
- A suspended `iterator()` segfaulted at interpreter exit: `Drop` called into Python during
  `Py_Finalize`. Rust never calls Python from `Drop`; the generator closes the cursor in its
  `finally` (`332cd67`).
- serde_json's `arbitrary_precision` reads `{"$serde_json::private::Number": "12"}` as `12`.
  Any document that could spell that key goes to Django's converter (#13).

## Consequences
- Instance state must match what stock's `Model.__init__` leaves, field by field ([0007](0007-code-must-not-be-able-to-tell.md)).
- Per row: model reads ~2.5-3x stock, `select_related` ~3x, `values_list` with no conversion
  about parity (SQLite, #13).
