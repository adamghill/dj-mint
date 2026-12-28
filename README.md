<h1 align="center">dj-mint</h1>
<p align="center"><em>Same fresh Django ORM, but now with mintier models.</em> 💚</p>
<p align="center"><a href="https://pypi.org/project/dj-mint/"><img alt="PyPI" src="https://img.shields.io/pypi/v/dj-mint"></a></p>

`dj-mint` speeds up Django ORM reads. Add it to `INSTALLED_APPS` and querysets return the same model instances, SQL and errors as before, with less Python work per query and per row.

Django still builds the `Query`, compiles the SQL and runs it on its own connection, so no new database backend is needed. `dj-mint` replaces two things: the per-row work of building model instances (done in Rust), and the per-query work of building and compiling a `Query` (skipped when an identical query shape was compiled before).

Note: this library was made with the help of AI/LLMs, although I wouldn't call it vibe-coded. In any event, if that offends your sensibilities, feel free to not use it. 😎

## Goals

- **Identical output.** Same rows, same SQL, same `_state` and `fields_cache`, same lazy loading, same exceptions. Anything that can't be proven identical falls back to stock Django.
- **Never slower than stock Django.** Checked by benchmarks and by call-count tests in CI.
- **No API changes.** `QuerySet`, managers, `values()`, `select_related()`, `only()`, `annotate()` and the rest work as before.
- **No configuration.** One package, one line in `INSTALLED_APPS`.
- **No new drivers or backends.** The test runner, middleware and database backends are untouched.
- **Django's own test suite passes** with `dj-mint` enabled.

## Getting started

```bash
pip install dj-mint      # or: uv add dj-mint
```

A prebuilt wheel includes the compiled extension. Building from source needs a Rust toolchain (`cargo`).

```python
# settings.py
INSTALLED_APPS = (
    # other apps
    "dj_mint",
)
```

### Opting in per queryset or model

To use `dj-mint` only where you choose, leave it out of `INSTALLED_APPS` and use:

```python
from dj_mint import MintModelIterable, MintQuerySet

qs = Book.objects.all()
qs._iterable_class = MintModelIterable        # per queryset

class Book(models.Model):
    objects = MintQuerySet.as_manager()        # per manager
```

## What it speeds up

- **Model hydration in Rust:** `list(qs)`, `iterator()`, `get()`, `first()`, `prefetch_related()`, including `select_related()` trees, `only()`/`defer()` and annotations.
- **`values()` / `values_list()`:** dicts, tuples and scalars are built in Rust. `named=True` uses the normal Python path.
- **Compiled SQL reuse:** querysets with the same structure (`filter(pages=1)` and `filter(pages=2)`) share one compile. Parameters are re-derived per call and checked against Django's own on first use.
- **Deferred `Query` construction:** `filter()`, `exclude()`, `order_by()`, `[a:b]`, `get()` and similar record what was asked for instead of automatically building a `Query` when the queryset is created.
- **`count()`, `exists()`, `aggregate()`:** served from the same cache.
- **Serialization:** `dj_mint.serialize(qs)` returns dicts straight from the database rows without building model instances. `dj_mint.to_json(qs)` returns a JSON string via `DjangoJSONEncoder` (or pass `encoder=` to use something faster, such as `orjson`).

## Benchmarks

Cost has two parts: a fixed cost per query (building the `Query`, compiling SQL, setting up hydration) and a cost per row. `dj-mint` reduces both, by different amounts.

Speedup over stock Django (stock time ÷ `dj-mint` time), one laptop, Django 6.1:

| query | fixed, SQLite | fixed, Postgres | per row, SQLite | per row, Postgres |
|---|---|---|---|---|
| `list(qs)` | 4.2× | 2.3× | 2.5× | 1.8× |
| `select_related()` | 5.4× | 4.0× | 2.6× | 1.6× |
| `only()` | 2.1× | 1.5× | 3.4× | 3.4× |
| `values()` | 3.6× | 2.1× | 1.5× | 1.4× |
| `values_list()` | 3.3× | 1.8× | 1.0× | 1.0× |

Queries that return a few rows get faster mostly from the fixed-cost savings, and large result sets from the per-row savings. `values_list()` has almost no per-row work to remove. A query that falls back to stock Django costs about the same as stock.

Treat the exact figures as indicative. They are wall-clock times that move with hardware, load and how much of a query is driver time. To get numbers for your machine, or your own models:

```bash
just bench-scaling                  # table above (--quick for a short run)
just bench-table                    # stock vs dj-mint on the bundled models
just bench-table --db-url postgres:///benchdb
just bench-djox                     # adds a djox column
uv run python django_orm_bench.py --settings myproj.settings --model shop.Order --rows 20000
```

To benchmark call counts instead of timings:

```bash
just bench-calls                    # Python calls per query and per row, stock vs dj-mint
just bench-instructions-docker      # CPU instruction counts under valgrind (Linux; Docker on a Mac)
just bench                          # pytest-benchmark pairs, for tracking regressions locally
```

`tests/bench/test_forms.py` pins how much Python work `dj-mint` does compared with stock for about 45 query forms, including ones that fall back, so a change that makes any of them slower fails.

### With django-auto-prefetch and fetch modes

[django-auto-prefetch](https://github.com/tolomea/django-auto-prefetch) and Django 6.1's `FETCH_PEERS` avoid N+1 queries. `dj-mint` solves a different problem: it doesn't change which queries run, it makes each one cheaper. You can use them together. Reading a foreign key on 1,000 rows, each with a different related row (SQLite):

| | queries | stock Django | with `dj-mint` |
|---|---|---|---|
| default | 1,001 | 98 ms | 36 ms |
| `django-auto-prefetch` | 2 | 14.7 ms | 10.5 ms |
| `FETCH_PEERS` | 2 | 13.2 ms | 9.1 ms |
| `prefetch_related()` | 2 | 12.8 ms | 8.8 ms |

How much `dj-mint` speeds up each setup (stock time ÷ `dj-mint` time, SQLite / Postgres):

| query | default | `django-auto-prefetch` | `FETCH_PEERS` |
|---|---|---|---|
| `get()` | 4.3× / 2.0× | 4.1× / 2.0× | 3.9× / 1.8× |
| `list(qs)`, 10 rows | 4.2× / 2.4× | 3.6× / 2.2× | 3.9× / 2.2× |
| foreign key read, 1,000 rows | 2.7× / 1.7× | 1.4× / 1.4× | 1.5× / 1.3× |
| `select_related()`, 1,000 rows | 3.2× / 2.3× | 2.6× / 2.1× | 1.0× / 1.0× |

`FETCH_PEERS` with `select_related()` runs as stock Django.

`just bench-fetching` runs this comparison (`DJ_MINT_TEST_DB=postgres:NAME` for Postgres).

## Serialization

`serialize()` is for read paths where the database is the source of truth. It does not validate. If you need validation, resolvers or computed fields, use `django-ninja`, DRF or `pydantic`.

Limits:

- `prefetch_related()` results are not included. Dicts contain only the columns the query selected.
- Custom `__init__`, `from_db` and descriptors are ignored, since no model instances are built. Annotations appear as keys.
- `extra()` and select shapes it can't map raise `dj_mint.IneligibleError`.

## How it works

`install()` (called when the app loads) patches Django's `ModelIterable`, `ValuesIterable` and related classes, a few `QuerySet` methods and `SQLCompiler.execute_sql` in place. Class identity doesn't change, so `issubclass()` checks, third-party iterable subclasses and pickled querysets behave as before. `uninstall()` reverses it.

`AGENTS.md` describes the architecture and the rules that keep output identical to Django's.

## Database support

- **PostgreSQL:** primary target, fully tested with `psycopg` 3.
- **SQLite:** fully tested. Gains are smaller because datetime, decimal and UUID parsing still goes through Django's Python converters.
- **MySQL, MariaDB, Oracle:** not tested and not supported.

## Testing

Supported: Python 3.11–3.15 with Django 5.2, 6.0 and 6.1. Tests compare every fast-path result against stock Django, including the SQL and the resulting model state.

```bash
just test                       # unit tests, in-memory SQLite
just test-postgres              # same on Postgres (DJ_MINT_TEST_HOST if not a /tmp socket)
just matrix                     # the CI matrix (every Python x Django) locally, via nox
just test-django-suite          # Django's own test suite with dj-mint enabled
just test-django-suite queries lookup   # only some Django test modules
just test-packages              # test suites of 14 third-party packages, with and without dj-mint
just check                      # lint, types, Rust lint and unit tests
```

`tests/unit` and `tests/bench` configure Django differently, so run them as separate `pytest` invocations (the `just` recipes already do).

Beyond the example-based tests there is a differential fuzzer: it builds random queryset chains, runs them with `dj-mint` and with stock Django, and compares the rows and the SQL. Run it longer with `HYPOTHESIS_PROFILE=thorough just test -k fuzz`.

The Django suite recipe clones the matching Django source into `.cache/` once and runs it under `dj_mint`. If there are failures it runs stock Django too and compares the two sets, so environment problems on your machine can't hide a real regression. A few tests that mock internals `dj-mint` replaces (for example `compiler.cursor_iter`) are listed in `ci/django_suite_allow.txt`. Any other difference (a different row, a different query, a different error) is a bug.

`just test-packages` does the same with packages that have their own queryset, manager or `Query` classes: django-auto-prefetch, django-cte, django-guardian, django-model-utils, django-modeltranslation, django-mptt, django-parler, django-polymorphic, django-safedelete, django-simple-history, django-taggit, django-tree-queries, django-treebeard and Wagtail. It runs on SQLite, every week in CI. One django-mptt test fails with `dj-mint` because it compares `type(qs)` (see [Caveats](#caveats)).

## Development

```bash
just sync         # uv sync + maturin develop --release; re-run after any change under src/
just build        # the release's abi3 wheel and sdist into dist/
just fmt          # format and autofix
just lint         # ruff
just type         # ty
just rust         # cargo fmt --check and clippy
```

Tests import the compiled extension, so a stale build gives confusing failures. `maturin build --release --features abi3` produces a single wheel for every Python from 3.11.

## Caveats

- Your own `QuerySet` class gets the full speedup if it only adds methods, or overrides `_fetch_all()` or write methods such as `delete()`. If it overrides anything else of Django's (`_clone()`, `filter()`, `__init__()`), its queries keep the faster rows but build a `Query` each time.
- `type(qs) is MyQuerySet` is `False` for a filtered queryset, even though `type(qs)` prints as `MyQuerySet`: dj-mint builds a subclass of it. `type(qs) is QuerySet` is `False` for Django's own too. Use `isinstance(qs, MyQuerySet)`, or `qs.__class__ is MyQuerySet` for an exact check.
- Compiled SQL is cached per query shape (structure, not values) for supported query forms. Everything else compiles normally each time.
- Status: alpha. The Django suite passes, but it hasn't run under production traffic.

## License

MIT
