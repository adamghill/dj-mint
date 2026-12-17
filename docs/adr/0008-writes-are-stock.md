# 0008. Writes are always stock

Status: Accepted · 2026-12-12 · [`59c50e3`](https://github.com/adamghill/dj-mint/commit/59c50e3) ([#9](https://github.com/adamghill/dj-mint/pull/9))

## Context
A write's time is mostly the database (transactions, index maintenance, constraints) plus
per-write Django work (signals, `pre_save()`, the deletion Collector), so Python savings are a
small share. Write paths are also where a mistake costs most. Measured before this decision,
chains ending in a write ran *slower* than stock (`save()` 0.82, `update()` 0.75-0.83):
mint recorded the `filter()` for a read, then rebuilt it.

## Decision
- dj-mint only serves reads. `mode.py` wraps the write entry points (`save_base`, `delete`,
  `update`, `_update`, `_raw_delete`, `bulk_create`, `bulk_update`, related-manager
  `add/remove/clear/set/create`). Inside one, every queryset Django builds runs stock,
  including the Collector's cascade reads.
- `LazyQuerySet` hands write methods to the realized queryset in one step.
- The goal for writes is no slower than stock, never faster. Don't add a write fast path.
- `select_for_update()` reads stay on the read path: same rows, and stock measured 1.05x.

## Consequences
- `save()` ~1.0x; `filter().update()`/`delete()` ~1.1x stock, the recording floor ([0006](0006-lazy-querysets.md)).
- `tests/unit/test_writes_are_stock.py` fails if any other dj-mint code runs inside a write,
  including a write entry point dj-mint forgot to wrap.

## Alternatives considered
- Build the write's `Query` from the recorded ops instead of replaying `filter()`: would get
  under stock, but reimplements more of Django on the write path. Rejected.
- Route `select_for_update()` to stock: slower than stock. Rejected.
