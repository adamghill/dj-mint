# 0001. Keep Django's Query, compiler and connection; replace only the per-query and per-row work

Status: Accepted · 2026-12-06 · `4a63ffe`, `fd73a96`, `af78795`

## Context
Profiles of ordinary reads show two costs that aren't the database: building and compiling a
`Query` for every call (the same shape, request after request), and building model instances,
dicts or tuples from each row in Python. A separate ORM or a new database backend could remove
both, but every app would have to change its code, and its own tests would no longer exercise
the code path production uses.

## Decision
- Django still builds the SQL (on a cache miss), owns the connection and runs every query, so
  no new driver or backend is needed and the test runner, middleware and backends are untouched.
- dj-mint replaces two things only: the per-row work (Rust, 0003) and the per-query compile
  (a cache of Django's own SQL, keyed by the query's shape, 0004; lazy querysets, 0006).
- Anything dj-mint can't prove equivalent falls back to stock (0007).

## Consequences
- Apps adopt it by adding the app; nothing in their code changes (0002).
- Speedups are bounded by Python time: with a remote database most of a query's time remains.
- Only SQLite and Postgres are tested and supported; MySQL, MariaDB and Oracle are not.

## Alternatives considered
- A separate fast ORM API (the `djox` comparison column in `django_orm_bench.py`): faster in
  places, but callers must rewrite their queries. Rejected for dj-mint's goal.
- A custom database backend: it would only see SQL and rows, after the costs above are paid.
