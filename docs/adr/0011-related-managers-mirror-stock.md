# 0011. Related managers on the fast path, mirroring stock per Django version

Status: Accepted · 2026-12-12 · [`88320a2`](https://github.com/adamghill/dj-mint/commit/88320a2) ([#10](https://github.com/adamghill/dj-mint/pull/10))

## Context
`author.books.all()` fell back to stock entirely, slightly slower than stock (1.01-1.05x),
because stock attaches the owner to each row (`_known_related_objects`).

## Decision
Hydrate natively and attach the owner per row exactly as stock does: skip a relation that's
already cached, a missing key (`qs1 | qs2`), and attach before each row is yielded. Whether a
row whose FK column is deferred is skipped (6.1) or loaded (5.2/6.0, one query per row) is read
from stock's own source (`iterables._SKIP_DEFERRED_KNOWN`).

## Consequences
- `a.books.all()` 200 rows 0.56x stock time; `[:3]` 0.72x.
- 20% of fuzz chains start from a related manager (`fuzz_helpers.RELATED_ROOTS`).
