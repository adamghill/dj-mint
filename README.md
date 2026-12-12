<h1 align="center">dj-mint</h1>
<p align="center"><em>Same fresh Django ORM, but now with mintier models.</em> 💚</p>

`dj-mint` is a Rust fast path for turning raw SQL output into Django model instances. Add it to `INSTALLED_APPS` and your models automagically come back faster.

Django builds the `Query`, compiles the SQL, and runs it on Django's own connection, so no new backend is needed — only the per-row model construction is replaced by a Rust function that allocates the instance and fills in the data.

Note: this library was made with the help of AI/LLMs, although I wouldn't call it vibe-coded. In any event, if that offends your sensibilities, feel free to not use it. 😎

## 🎯 Goals

- **Drop-in replacement.** Same objects, same `_state`, same `fields_cache`, same lazy loading, same output.
- **No API changes to the ORM.** `QuerySet`, managers, `values()`, `values_list()`, `select_related()`, `only()`, `annotate()` — everything works the way you expect.
- **Easy to install and use.** One package, one line in `INSTALLED_APPS`, zero configuration.
- **No new drivers or backends.** Laser-focused on model hydration — test runner, middleware, and database backends are left untouched.
- **All of Django's tests pass.** Django-compatibility is ensured by running the entire Django test suite with `dj-mint` with results identical to stock Django.
- **Just performance.** No new concepts to learn, no decorators, no schema, just add the library to `INSTALLED_APPS`, and you're done.

## 🚀 Getting started

### 1. Install

```bash
pip install dj-mint      # or: uv add dj-mint
```

A prebuilt wheel ships a compiled extension; building from source needs a Rust toolchain (`cargo`).

### 2. Add to `INSTALLED_APPS`

```python
# settings.py
INSTALLED_APPS = (
    # other apps
    "dj_mint",
)
```

### Opt in instead of global

If you want to opt-in per model instead of enabling `dj-mint` globally:

```python
from dj_mint import MintModelIterable, MintQuerySet

qs = Book.objects.all()
qs._iterable_class = MintModelIterable        # per queryset

class Book(models.Model):
    objects = MintQuerySet.as_manager()        # per manager
```

## ✨ Features

- **Model hydration in Rust** — `list(qs)`, `get()`, `first()`, `prefetch_related`, `iterator()`.
- **`select_related()` trees** — forward FK, reverse one-to-one, nested relations, filtered relations, multi-table inheritance ordering. Column slices, NULL existence checks, and `fields_cache` population happen in Rust from a spec built once per query.
- **`only()` / `defer()`** — deferred fields stay deferred and lazy-load on access, exactly like normal Django.
- **`annotate()`** — selected annotations (`Count`, expressions, ...) are set on the instance in Rust, matching `ModelIterable`'s `setattr` loop.
- **`values()` / `values_list()` / `flat=True`** — dicts, tuples, and scalars emitted in Rust. `named=True` stays on the normal Python path (namedtuples are already cheap).
- **Compiled-SQL reuse across querysets** — queries with the same shape (`filter(pages=N)` vs `filter(pages=M)`, same order/slice/columns) share the first compile's SQL and compiler; params are re-derived per call and verified against Django's own once per shape. SQL still always comes from `as_sql()` — anything outside the whitelist (`extra()`, annotations, subqueries, ...) just compiles normally. Joined lookups are modeled — forward/reverse FK and O2O hops, M2M through-joins, `T%d` self-join aliases, `trim_joins` collapsing (`author__id`), `Q()` trees, and JoinPromoter INNER/LOUTER voting.
- **Deferred queryset construction** — `filter()` / `exclude()` / `order_by()` / `reverse()` / `[a:b]` / `select_related()` on a fresh queryset record the operation instead of building a `Query` (a `LazyQuerySet` — a real `QuerySet` subclass, so `isinstance` checks and unlisted methods still work; `.query` materializes on demand). The first evaluation of each op-shape verifies the recorded ops produce the same SQL/params the real `Query` would before the cache entry is trusted.
- **`count()` / `exists()` / `aggregate()`** — single-result queries go through the same shape cache, skipping `get_aggregation()`'s clone and `as_sql()` on hits. On a lazy chain, `count()`/`exists()` capture Django's own aggregate SQL the first time, so a cached shape never builds a `Query` at all.
- **Serialization** — `dj_mint.serialize(qs)` emits dicts straight from raw rows, no model objects ever built; `select_related()` becomes nested dicts. 
- **JSON output** — `dj_mint.to_json(qs)` outputs a ready-to-serve response body via `json.dumps(DjangoJSONEncoder)`. Or pass `to_json(qs, encoder=lambda r: orjson.dumps(r, default=str).decode())` to swap in a faster codec — note it is *not* byte-identical to `DjangoJSONEncoder` for datetimes (microseconds vs milliseconds) or timedeltas (`1 day, 0:00:00` vs ISO 8601); UUIDs and Decimals match.

## 🛡️ The safety rule

`dj-mint` only uses the fast Rust path when it can produce output **identical** to `Model.from_db()`. Anything else silently falls back to the normal `ModelIterable`:

- custom `__new__`, `__init__`, `from_db()`, or `__setattr__`
- a descriptor on a concrete field's attname other than Django's deferred/FK/file descriptors (`FileField`/`ImageField` are fine)
- `pre_init`/`post_init` signal listeners (checked per iteration; this includes `ImageField` with `width_field`/`height_field`)
- `extra()`, `union`/`intersection`/`difference`, explicit select lists
- composite primary keys, `known_related_objects`, `FETCH_PEERS` fetch mode

The worst case is designed to always be "as fast as normal Django", but the output will never be different.

## 📊 Benchmarks

`django_orm_bench.py` in the repo measures normal Django vs two `dj-mint` approaches vs `djox` (for comparison). 

Postgres, measured on one laptop — treat these as "roughly 1.3–2x depending on
the row shape" rather than promises; the ratio moves with hardware, load, and
how much of the query is driver work vs hydration. Small queries are a wash:
when there's barely any hydration work, there's nothing to speed up, and the
worst case lands within a few tens of microseconds of stock.

| workload, 10,000 rows | `dj-mint` vs normal Django |
|---|---|
| narrow model | ~1.4x |
| wide model (JSON, Decimal, UUID, dates) | ~1.3x |
| wide + `select_related` | ~1.3x |
| `values_list()` | ~1.9x |

| workload, 100 rows | `dj-mint` vs normal Django |
|---|---|
| narrow model | ~1.0x |
| wide model | ~1.0x |
| wide + `select_related` | ~1.3x |
| `values_list()` | ~0.9–1.1x |

Op-level numbers, SQLite in-memory (where the compile/construction
overhead lives — the shapes here are `order_by('pk')` chains on the bench
models):

| op | `dj-mint` vs normal Django |
|---|---|
| `qs().count()` | ~4.2–4.5x |
| `qs().exists()` | ~2.1–2.2x |
| `list(qs)` narrow, 10k rows | ~2.1x |
| `list(qs)` wide, 10k rows | ~1.7x |
| `list(qs)` wide + `select_related`, 10k rows | ~1.8x |
| `qs.iterator()` | ~1.8–2.5x |

Joined where-leafs (`filter(author__name=...)`, multi-hop chains) and
`select_related` chains are part of the shape key — they cache and hit like
everything else.

```bash
uv run python django_orm_bench.py                        # SQLite
uv run python django_orm_bench.py --db-url postgres:///benchdb
uv run python django_orm_bench.py --db-url 'postgres://postgres@%2Ftmp/benchdb'  # %2Fhost = Unix socket (lower latency noise)
just bench-djox                                          # adds a djox column
```

For regression tracking there's also a pytest-benchmark suite:

```bash
uv run pytest tests/bench  # normal Django vs dj-mint pairs
uv run pytest tests/bench --benchmark-compare-fail mean:10%  # fail on >10% regression
nox -s bench
```

Each test runs the same workload twice (stock and patched) so a regression shows up relative to its own baseline rather than a stored constant. A separate eligibility catalog asserts ~8 representative queryset shapes still take the fast path - a queryset silently falling back is a considered a performance regression.

### Why not more?

Elapsed-time attribution of stock `list(qs)` on Postgres: 

- ~50% driver + SQL
- ~10–20% column converters
- ~30–50% model hydration

`dj-mint` removes most of the last two. `psycopg3` with the
binary/C implementation is already at raw libpq speed, so there are no easy wins there.

## 🧾 Serialization

`serialize()` is for read paths where the database is the source of truth. It does not validate — if you need schema validation, resolvers, or computed fields, that's what `django-ninja` / `DRF` / `pydantic` are
for.

Limits:

- `prefetch_related()` results are not included — dicts contain only the columns the query selected.
- Custom `__init__`/`from_db`/descriptors are *ignored*, not applied — no model instances are ever built. Annotations appear as keys.
- `extra()` and select shapes it can't map raise `dj_mint.IneligibleError`.

## 🔧 How it works

```
Book.objects.select_related("author")[:10000]
  │  Django: Query -> compiler -> SQL -> cursor (unchanged)
  ▼
per fetchmany() chunk:  # same fetch timing as stock
  hydrate_tree() in Rust:
    per column: identity / JSON decode / int->bool / call Django's converter
    obj = model.__new__(); obj.__dict__[attname] = value
    obj._state = fresh ModelState(db=..., adding=False)
    for each related: pk NULL check -> same, then fields_cache[name] = obj
    for each annotation: setattr(obj, name, converted)  # like stock
```

`install()` patches `__iter__` on Django's own `ModelIterable` /
`ValuesIterable` / `ValuesListIterable` / `FlatValuesListIterable` in place,
plus `QuerySet.filter` / `exclude` / `order_by` / `reverse` / `__getitem__`
(deferral to `LazyQuerySet`), `QuerySet.count` / `exists`, and
`SQLCompiler.execute_sql` (the `SINGLE` interception that serves
`count`/`exists`/`aggregate` from the shape cache and captures aggregate SQL
for lazy chains).

Class identity doesn't change, so `issubclass()` checks (`in_bulk()`,
`prefetch_related()`), third-party iterable subclasses, and pickled
querysets behave exactly as before.

JSON decoding uses `serde_json` with `preserve_order` + `arbitrary_precision`;
numbers go through CPython's own `int()`/`float()`, so key order, big ints,
and float rounding match `json.loads`. Anything `serde` can't represent
(NaN/Infinity, invalid JSON, lone surrogates) is handed to Django's
`JSONField.from_db_value` instead.

## 🗄️ Database Support

- **PostgreSQL** — primary target, fully tested (`psycopg3`).
- **SQLite** — fully tested. The win is smaller here because SQLite parses
  datetime/decimal/uuid in Python converters, which `dj-mint` currently calls
  rather than re-implementing.
- **MySQL / MariaDB / Oracle** — not tested and not officially supported.

## 🧪 Testing

Project tests run a real test app on Django 5.2, 6.0, and 6.1. Every
fast-path result is compared against stock Django:

```bash
pytest tests/unit                                  # in-memory SQLite
DJ_MINT_TEST_DB=postgres:mydb pytest tests/unit    # Postgres
DJ_MINT_TEST_HOST=localhost                        # if not /tmp socket
```

`tests/unit` and `tests/bench` configure Django differently, so run them in
separate `pytest` invocations.

`HYPOTHESIS_PROFILE=thorough pytest tests/unit/test_fuzz.py` runs the differential fuzzer much longer (CI does this weekly).

`nox` covers the supported matrix (needs `cargo` to build the wheel):

```bash
nox -s tests   # py3.11–3.14 × django 5.2/6.0/6.1
nox -s lint    # ruff
nox -s rust    # cargo fmt + clippy
```

**Testing policy.** Every fast-path evaluation must produce output identical
to stock Django on the same inputs — same objects, same SQL, same side
effects. The acceptable diffs are whitebox-only: tests that mock internals
`dj-mint` legitimately replaces (e.g. `compiler.cursor_iter`, which the Rust
fetch path doesn't call) are listed in `ci/django_suite_allow.txt`. Anything
else — a different row, a different query, a different error — is a bug.

**Verifying against Django's own test suite.** The suite runs with
`dj_mint.install()` applied, for the exact Django version that's installed:

```bash
just test-django-suite                  # full suite on SQLite
just test-django-suite queries lookup   # a subset
```

It clones the matching django source into `.cache/` once, runs
`runtests.py` under `dj_mint`, and — only if mint reports failures — runs
the stock baseline and diffs the failure sets (`ci/compare_django_suite.py`).
Comparing against stock on the same run means environment gaps (missing
postgis/geoip/whatever) can never mask a real regression. CI has the same
flow as a manually-triggered workflow (`django-suite`) across the whole
python × django matrix, plus a Postgres leg.

```python
# ci/djmint_sqlite.py — copied into the django checkout's tests/
from test_sqlite import *  # noqa
import dj_mint
dj_mint.install()
```

```bash
python runtests.py --settings=djmint_sqlite --parallel 8   # the whole suite
```

Whole-suite status (19,749 tests, Django 6.1; same failures as stock):

| backend | stock Django | dj-mint |
|---|---|---|
| SQLite | 5 errors (`admin_scripts`, environment) | same 5 |
| Postgres | 7 errors (`admin_scripts`, `unaccent` extension) | same 7 |

## 🛠️ Development

```bash
maturin develop --release     # build the extension into the venv (re-run after any src/*.rs change)
maturin build --release --features abi3   # one wheel for every Python >= 3.11 (what release.yml ships)
ruff check python tests       # lint (config in pyproject.toml)
ty check python               # typecheck
cargo fmt --check && cargo clippy -- -D warnings
```

Layout:

- `src/lib.rs` — `hydrate`, `hydrate_tree`, `convert_rows`, `serialize_tree` plus `fetch_*` variants that also run the `cursor_iter` fetch loop in Rust (PyO3, unsafe CPython API; spec column indexes are bounds-checked at parse time)
- `python/dj_mint/` — `__init__.py` re-exports the public API from: `iterables` (the QuerySet iterables), `patching` (`install`/`uninstall`), `queryset` (`MintQuerySet`), `serialization` (`serialize`/`to_json`), `eligibility`, `conversion` (per-column op plan, cached per connection by column layout; `ConversionPlan.native` is the same plan parsed once by Rust), `specs` (column layouts for the native module), `execute` (compile-then-execute, per-`Query` compile cache), `shape` (structural query fingerprints + param re-derivation), `cache` (the bounded process-wide `SHAPE_CACHE`), `single` (`count()`/`exists()`/`aggregate()` via `mint_execute_sql`), `lazy` (`LazyQuerySet` op recording + lazy shape keys), `hydration` and `exceptions` (`IneligibleError`); `_djmint.pyi` is the stub for the native module. See `AGENTS.md` for the invariants contributors must keep
- `tests/unit/` — pytest suite: queryset-level parity with stock Django (`test_install`, `test_hydrate`, `test_serialize`), direct tests of the native module (`test_native_*`), and differential fuzzing against stock (`test_fuzz`: seeded random chains + hypothesis)
- `tests/bench/` — pytest-benchmark suite
- `tests/testapp/` — the models and shared Django settings both suites use
- `django_orm_bench.py` — the benchmark (raw cursor → values → list →
hydration-only → end-to-end → djox)

## ⚠️ Caveats

- No async (`aiter`, `aget`, ...) — those route through stock iteration.
- Compiled SQL is cached per *shape* (structure, not values) for the
  whitelisted query forms — same-shape querysets skip `as_sql()` after the
  first compile, self-checked against Django's own params on first use.
- `Cargo.lock` pins `indexmap` 2.7.x so the crate builds with older stable
cargo (newer indexmap needs edition 2024 / cargo >= 1.85).
- Status: prototype. The Django suite is green, but it hasn't survived
production traffic yet.
