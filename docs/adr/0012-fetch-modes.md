# 0012. Django 6.1 fetch modes: queryset state, served natively

Status: Accepted · 2026-12-12 · [`5bfcebe`](https://github.com/adamghill/dj-mint/commit/5bfcebe) ([#16](https://github.com/adamghill/dj-mint/pull/16))

## Context
`.fetch_mode()` (FETCH_ONE, FETCH_PEERS, FETCH_RAISE) changes how later attribute loads behave,
not the main query's SQL. FETCH_PEERS fell back to stock late and ran 1.06-1.23x stock.

## Decision
- The mode is part of the lazy cache key and stamped on every instance's `_state`.
- FETCH_PEERS reads are served natively: one shared list of weakrefs per read, set on every row
  before it is yielded, as stock does.
- FETCH_PEERS with `select_related()` goes to stock (one peer list per relation).
- The mode is checked by identity against `DEFAULT_FETCH_MODE` first, so default reads pay no
  call. Django < 6.1 is untouched.

## Consequences
- FETCH_PEERS 10 rows 1.23 → 0.32x stock time; FETCH_ONE/RAISE unchanged (~0.3-0.4x).
- The fuzzer has a `fetch_mode` step and a `touch` terminal that runs the later load.

## Deferred
- Native FETCH_PEERS + `select_related()` (per-relation peer lists): opt-in feature, stock
  speed is acceptable.
- Detecting N+1 loads in dj-mint: FETCH_RAISE already does it in tests; out of scope.
