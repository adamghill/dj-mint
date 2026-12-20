# 0022. Postgres datetimes: Django 6.1's `timestamptz` loader on 5.2 and 6.0

Status: Prototype · 2026-12-20 · [#29](https://github.com/adamghill/dj-mint/pull/29)

## Context
On Django 5.2 and 6.0 with psycopg 3, `BaseTzLoader` inherits from psycopg's pure-Python
`timestamptz` loader: a regex and several datetime operations for every value, before dj-mint
sees the row. psycopg's C loader never runs. Django 6.1 fixed it by wrapping whichever loader
psycopg registered ([#36960](https://code.djangoproject.com/ticket/36960)). It is a speedup, so
Django's policy wouldn't backport it.

## Decision
`tzloader.py` does what 6.1 does, on 5.2 and 6.0 only:

- **In place, on `BaseTzLoader`.** A connection builds its loader classes when it opens, so
  replacing the class would miss the connection whose signal triggers the patch. Django's adapters
  can't be imported without psycopg, hence the signal (`connection_created`).
- **If psycopg's C loader raises, stock parses the value again** and raises its own error.
- **Stock's loader runs** inside a write ([0008](0008-writes-are-stock.md)), without psycopg's C
  implementation, and if a project registered its own `timestamptz` loader.
- **On 6.1 it does nothing.** Delete it when 5.2 and 6.0 are no longer supported.

## Measured
Loader on against off, dj-mint installed in both, 7 columns with 2 datetimes, local Postgres,
Python 3.14, Apple silicon. Median of 40 interleaved pairs:

| read | Django 5.2 | Django 6.0 |
|---|---:|---:|
| `get()` | 1.08x | 1.08x |
| 25 instances | 1.65x | 1.66x |
| 1,000 instances | 1.79x | 1.76x |
| 25 `values()` | 1.65x | 1.65x |
| 1,000 `values()` | 1.86x | 1.96x |
| 25 `values()`, no datetimes | 0.99x | 1.00x |

## Rejected: parsing in Rust
A Rust loader came first, and wasn't kept. It parsed UTC text itself, on every Django
version. On 5.2 it was only somewhat faster than this (25 instances: 1.70x). On 6.1, with the
abi3 build that is released, it gained 3-8% on lists and measured 0.98x on a one-row `get()`. Not
worth about 270 lines of Rust.

## Consequences
- Raw cursors get the faster loader too: the patch is below the ORM.
- Malformed text that psycopg's C loader accepts and its Python loader doesn't is an accepted
  difference (`AGENTS.md`): Postgres never writes it.
- Postgres isn't in the speed gates, so nothing stops this from regressing. `psycopg[c]` is
  expected to work as `psycopg[binary]` does, but wasn't tested.
