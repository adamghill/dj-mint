# 0007. Code using dj-mint must not be able to tell; list the accepted differences

Status: Accepted · 2026-12-12 · [`5bfcebe`](https://github.com/adamghill/dj-mint/commit/5bfcebe) ([#16](https://github.com/adamghill/dj-mint/pull/16))

## Context
The earlier rule, "same `_state` as stock", was stricter than its purpose. Stock creates an
empty `_state.fields_cache` dict as a side effect for rows with a non-null FK; matching that on
every row costs a dict per row and no code can see the difference. The purpose is that
adopting dj-mint can't break anyone's code.

## Decision
- **The one rule:** same rows and values, same SQL (and query count and order), same errors,
  signals and router calls, and the same instance state anything reads.
- When unsure whether something is observable, assume it is. Anything the fast path can't prove
  equivalent falls back to stock; a cache that guesses wrong is a correctness bug.
- Internal state may differ only where nothing can observe it, and each case is listed under
  "Accepted differences" in AGENTS.md with the reason. Today: `_state.fields_cache` may be
  absent where stock has an empty dict (only `vars(obj._state)` sees it).

## Consequences
- Router calls are observable: each evaluation reads `qs.db` once (#8, #19).
- `iterator()` fetches stock's chunk size, and opens the same kind of cursor (#16, #19).
- Some speedups are off the table because they are observable ([0020](0020-rejected-observable-speedups.md)).
