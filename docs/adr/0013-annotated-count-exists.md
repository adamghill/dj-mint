# 0013. Annotated `count()`/`exists()`: cache under the whole lazy shape when annotations add no params

Status: Accepted · 2026-12-12/14 · [`5b2c5fb`](https://github.com/adamghill/dj-mint/commit/5b2c5fb) ([#8](https://github.com/adamghill/dj-mint/pull/8)), [`4c84177`](https://github.com/adamghill/dj-mint/commit/4c84177) ([#21](https://github.com/adamghill/dj-mint/pull/21)), [`08265db`](https://github.com/adamghill/dj-mint/commit/08265db) ([#22](https://github.com/adamghill/dj-mint/pull/22))

## Context
`count()`/`exists()` after `annotate()` ran a GROUP BY or wrapped aggregate query that the
count/exists cache had no shape for. Each call retried the capture, then rebuilt the chain for
stock: 1.4-1.6x slower than stock in frames. A later bug read the served/left verdict before the
capture had decided, so some chains retried forever (#21).

## Decision
- Record a verdict (`_ANN_SINGLE`) only once the capture has decided, so a chain left to Django
  stops trying (#8, #21).
- When the annotations put no params in the SQL (`F`, `Sum`, `Count`, `Max`, `Lower`, ...),
  cache the `count()`/`exists()` under `(model, db, kind_annotated, whole lazy shape)` and use
  the usual fill/verify/hit path (#22).
- Annotations with params (`F("x") + 1`) take the stock route without the wasted attempt.

## Consequences
- SQLite, stock ÷ mint: `annotate(Count).exists()` 0.84 → 3.01; `annotate(Sum).count()`
  0.88 → 1.46; `annotate(F).exists()` 0.65 → 1.67.
- Annotations with params remain ~1.3x stock's frames (gated).

## Alternatives considered
- **Send every `count()` to stock:** rejected. Plain and filtered `count()` beat stock (Postgres
  1.03-1.10x, SQLite 3.5x); the apparent slowness in `django_orm_bench.py` was database noise on
  a 10,000-row count ([0019](0019-benchmarks-measure-what-apps-run.md)).
- **Skip lazy recording for aggregate `annotate()`:** prototyped (`proto/agg-annotate-stock`),
  no gain: recording wasn't the cost. Rejected.
- **Key by where + joins only:** these chains' SQL is the same either way, but the whole shape
  is the safe key ([0005](0005-exact-keys.md)).
