# AGENTS.md

dj-mint is a Rust fast path for Django ORM reads. **The one rule: code using dj-mint must not be
able to tell.** Same rows and values, same SQL (and query count and order), same errors, same
signals and router calls, and the same instance state anything reads: `_state.adding`/`db`/
`fetch_mode`/`peers`, cached relations, deferred fields, prefetch caches. Internal bookkeeping may
differ only where nothing can observe it, and each such case is listed under "Accepted
differences" below. When unsure whether something is observable, assume it is. Anything the fast
path can't prove equivalent falls back to stock; a cache that guesses wrong is a correctness bug,
not a performance bug.

Before proposing a new approach, check `docs/adr/` for rejected and deferred ideas: a write fast
path, sending every `count()` to stock and skipping SQLite's placeholder conversion have already
been measured and turned down.

Conventions: `../django-lib-conventions/docs/conventions.md`, plus dj-bebop's layer (`../dj-bebop/docs/conventions.md`), which is stricter.

## Commands

```bash
just sync                        # uv sync + maturin develop --release -> python/dj_mint/_djmint*.so
                                 # RE-RUN after ANY src/*.rs change: tests import the compiled .so
                                 # and nothing rebuilds it for you (a stale .so fails confusingly)
pytest tests/unit                # ~25s, in-memory SQLite; DJ_MINT_TEST_DB=postgres:NAME for Postgres
                                 # (setup drops testapp_* tables a killed run left behind. On a Mac with
                                 # Postgres.app, a detached `( .. ) &` job is refused with a "trust"
                                 # authentication error: run Postgres tests in the foreground)
pytest tests/bench --benchmark-disable   # bench suite as a smoke test; separate invocation (see below)
just bench-calls                 # exact gates: Python call counts per query / per row (no timing noise)
just bench-scaling [--quick]     # fit t = a + b*n: fixed us/query vs us/row, stock vs mint
                                 #   --json base.json / --compare base.json gate a quiet machine
just bench-fetching [--quick]    # default / django-auto-prefetch / FETCH_PEERS models, each stock vs mint
just bench-instructions          # callgrind instruction counts (Linux + valgrind only; CI: instructions.yml)
just bench-instructions-docker   # the same on a Mac: valgrind has no Apple Silicon support, so it runs in a
                                 #   python:3.13-bookworm container (ci/valgrind.Dockerfile); needs Docker
just profile [WORKLOAD/VARIANT]  # flamegraph via chronon (needs Python 3.13+), e.g. wide/list_qs for stock;
                                 #   writes .cache/profile/. Shows where time goes, not whether it got faster
just matrix                      # uvx nox -s tests: python x django matrix locally (`-s tests-3.13` for one)
HYPOTHESIS_PROFILE=thorough pytest tests/unit/test_fuzz.py   # long differential fuzz
ruff check python tests && ruff format python tests
cargo fmt --check && cargo clippy -- -D warnings
just check                       # lint + ty + rust + tests (recipes no longer swallow failures)
just test-django-suite queries lookup    # Django's own suite under dj_mint (clones into .cache/)
just test-packages [--django 5.2] [mptt ...]   # third-party packages' own suites, stock vs dj_mint
                                 #   (~4 min for all 14; packages.yml runs it weekly)
```

Release: bump `version` in `pyproject.toml` (the only place it lives; `Cargo.toml` is not
published), then push a `X.Y.Z` tag. `.github/workflows/release.yml` builds abi3 wheels for
Linux (x86_64, aarch64), macOS (arm64, x86_64) and Windows (x64) plus an sdist, tests the native
ones, and publishes to PyPI with trusted publishing. `test.yml`'s `build` job builds and tests
the same wheels on every PR, so a platform that breaks shows up before a release.

- `tests/unit` and `tests/bench` configure Django differently: **separate pytest invocations**.
- pytest-django is installed, but only for its `settings`/`django_db_blocker` helpers: Django is set
  up by `tests/testapp/settings.py::configure()` and the session `data` fixtures create the tables
  themselves inside `django_db_blocker.unblock()` (pytest-django blocks DB access otherwise). Don't
  switch tests to its `db` fixtures: they would run inside a transaction, which hides what the
  cache/thread/multi-db tests exist to check.
- Two aliases exist: `default` (SQLite shared-cache in-memory, so threads see one DB; or Postgres)
  and `other` (always in-memory SQLite, so Postgres runs get a second *vendor*).
- `tests/testapp/models.py::PgThing` (ArrayField/HStoreField) exists only on Postgres runs; the
  `pgthing` fuzz target and `test_postgres_types.py` skip on SQLite.
- Matrix: Django 5.2 / 6.0 / 6.1 all pass `tests/unit` (check with throwaway venvs; `uv venv` +
  `uv pip install "django==5.2.*" pytest pytest-django hypothesis maturin`, then `maturin develop`).
  Aggregate `get_source_expressions()` has a different layout on 5.2 (`shape.expr_sig`); anything
  6.1-only must be guarded by `django.VERSION` (and `getattr(qs, "_cloning_enabled", True)`).
- Python 3.11-3.15 x Django 5.2 / 6.0 / 6.1 (`nox -s tests`). Build needs `cargo`.

Runtime switches: `DJ_MINT = {"ENABLED": False}` in Django settings makes the app a no-op;
`{"LAZY": False}` keeps hydration and the shape cache but drops the lazy layer. `dj_mint.stats()`
returns cache sizes and fallback counts (`apps.py`, `stats.py`). It deliberately has no hit counters:
a counter on every query costs more than it tells you.

Lazy ops recorded today: filter, exclude, order_by, reverse, slice, values, values_list,
select_related, annotate/alias, distinct (no fields), only/defer (one deferral per chain, plain
concrete fields), prefetch_related (never touches the Query: the shape ignores it and the lookups
run after the fetch). `count()` of a sliced chain is cached under the whole shape. `count()`/
`exists()` on a distinct chain go to stock because their cache keys omit DISTINCT. Anything else
realizes a real Query.

Run `just test-django-suite` before merging a change to the lazy layer or the shape cache: it has
caught bugs (pickling, grouped `count()`) that the unit tests, the fuzzer and CI all passed.
Anything dj_mint hangs on a `Query` must reduce to `None` when pickled or deep-copied
(`execute.CompileCache`).

Run `just test-packages` too: these packages bring their own `QuerySet`, `Query` and iterable classes,
which Django's suite hardly does. 0.1.0 returned soft-deleted rows with django-safedelete, and only its
suite showed it. A test that fails only with dj_mint is a bug; one that can't be goes in `ALLOWED` in
`ci/test_packages.py`, with the reason.

Never probe an unknown value with `hasattr()` before ruling out querysets: a missing attribute on a
`LazyQuerySet` goes through `__getattr__` and realizes it (`lazy.record._is_iterator`).

## Architecture (three layers, each independently disable-able in principle)

1. **Rust hydration** (`src/`). `ffi` raw CPython calls -> `convert` (per-column `Plan`/`ParsedPlan`)
   -> `spec` (parsed column layouts) -> `emit` (rows -> model instances / dicts / tuples) ->
   `fetch` / `iter` (the `cursor_iter` loop; `RowIter` for chunked reads). The Python side
   decides eligibility; Rust only validates that specs are internally consistent.
2. **Shape cache** (`shape.py`, `cache.py`, `execute.py`, `single.py`). Structurally identical
   querysets (`filter(x=1)` / `filter(x=2)`) share one compile; params are re-derived by
   `process_rhs()` and verified against Django's own when a shape is filled. A shape is filled on
   its *second* use (`cache.SeenSet`): filling costs more than stock's own compile, so a shape used
   once (a new offset, a one-off report) runs the plain path, and the lazy layer's first sight
   compiles without even walking a shape (`shape.plain_compile()`).
3. **Lazy querysets** (`lazy/`; its docstring maps the modules). `filter()/exclude()/order_by()/[a:b]/...` record ops
   instead of building a `Query`; evaluation maps ops straight onto the shape cache. This
   *reimplements* parts of Django's `names_to_path`, `trim_joins` and `JoinPromoter`.

Data flow: `QuerySet.__iter__` -> `iterables.py` (`model_plan`/`values_plan`) -> `ineligible_reason()`
-> shape-cache hit or compile -> `specs.py` + `conversion.py` plans (cached per connection) -> Rust.
`install()` (called from `apps.py`) monkeypatches Django classes **in place** so class identity is
preserved; `uninstall()` restores them. Fallbacks record `iterable.last_reason`.

## Invariants (break these and results go silently wrong)

- **dj-mint only serves reads.** Any method that writes runs stock, and so does every
  queryset Django builds while it runs (`_do_update`'s `filter(pk=..)`, the deletion Collector's cascade
  reads, a related manager's lookups): `mode.py` wraps the write entry points (`patching.WRITE_ENTRY_POINTS`,
  related-manager `add/remove/clear/set/create`) and every patched read entry checks `MODE.depth` first.
  The goal for writes is *no slower than stock*, never faster: don't add a write fast path.
  (`select_for_update()` reads stay on the read path: same rows, and stock would be slower.)
  `tests/unit/test_writes_are_stock.py` fails if any other dj_mint code runs inside a write.

- **Cache keys must contain everything that changes the SQL *or the params*, and value keys must
  be exact.** `==`/hash is not exact: `1 == 1.0 == True`, `Decimal("1") == Decimal("1.0")`,
  `0.0 == -0.0`, yet they prepare to different params. Key on `(type, repr)` - see
  `lazy.keys._param_vkey`. (This exact mistake shipped once and returned wrong rows.) A model instance
  is keyed by the columns its relation points at, not its pk: `to_field` makes them differ, and the
  column can change while the pk doesn't (`tests/unit/test_to_field_params.py`). Never put
  `BAD_DETAIL` (or any sentinel for "can't key this") in a key: it is one object for every
  unkeyable value, so they all share a slot. Don't memoize instead (`lazy.record._check_annotations`).
- **Classify values after `get_prep_value()`, never raw.** Django dedupes `IN` values and decides
  `bool`-ness *after* prep: `[0, 0.0]` is 1 raw value but 2 placeholders on a CharField;
  `flag=1`/`flag=0` are `True`/`False` and render as `WHERE flag` / `WHERE NOT flag` on Postgres.
  `shape.lookup_detail(..., prepped=False)` does this for lazy (raw) values. Bugs of this kind only
  show on some backends: run the fuzzer on Postgres too (`DJ_MINT_TEST_DB=postgres:NAME`).
- First-use verification only checks the *first* values seen for a shape, so it cannot catch a
  memo that conflates values. The differential fuzzer (`test_fuzz.py`) is what catches those.
- Never read a mutable module global through `from x import _name` (it copies the value at import):
  use an accessor (`conversion.plans_generation()`).
- Never call Python from a Rust `Drop` (can run during `Py_Finalize`). `RowIter` closes its cursor
  from the Python generator's `finally`.
- Caches are bounded via `ShapeCache.put()` (evicts the oldest tenth). Don't write `d[k] = v` to a
  cache or `clear()` it on overflow.
- Fallback must be exact: when unsure, return `None`/`LEFT_TO_DJANGO` and let Django do it.
- `except Exception` only around a call into Django or user-extensible code (`get_field`, field,
  lookup and transform constructors, `get_prep_value`, `output_field`), and only to fall back to
  stock. Keep dj-mint's own logic out of the `try`: a bug there becomes a silent fallback that
  every test passes. Mark each one `# noqa: BLE001 - <why>`; ruff's `BLE` rejects it otherwise.
- Global cache entries must not retain request data. `SHAPE_CACHE` entries and
  `query._dj_mint_compile` hold `execute.detach_compiler(compiler)`: select layout, `klass_info`,
  `col_count`, no where tree / params / literals. Storing the real compiler also creates a
  `Query <-> compiler` reference cycle that Django's `test_select_related_memory_leak` flags. Add
  a case to `tests/unit/test_retention.py` for any new cache.
- The value-keyed memos in `lazy/` (`ShapeCache(kind="memos")`) intentionally map *content* to
  results, so they do hold literals until evicted. They are bounded; `cache.set_limits(memos=0)`
  switches them off. Annotation memos are keyed by `_exact_expr_key` - never by the expression
  object (`Value(1) == Value(1.0) == Value(True)` under `Expression.__eq__`).
- `ShapeCache` writers take `.lock` (eviction iterates the dict); reads stay lock-free. Never
  `del cache[k]` outside the lock.

- **A project's QuerySet class records only if it overrides nothing the lazy layer skips.** Its
  chains are a generated `(Q, LazyQuerySet)` subclass (`lazy.queryset._custom_lazy_class`, ADR 0023), so its
  methods run first. A new shortcut past a stock method must not skip one listed in
  `lazy.queryset._OVERRIDABLE`. Build a lazy queryset with `type(self)(...)` or the class `_lazy_class_for()`
  returns, never `LazyQuerySet(...)`, and call `QuerySet._fetch_all(realized)`, not
  `realized._fetch_all()`: that would run the project's override twice.

- **Every cached SQL is keyed on a plain `Query`.** `query_shape()`, `_single_shape()`, `_lazy_class_for()`
  and `compile_fingerprint()` each check `type(query)`: a project's `Query` subclass can filter or
  compile differently and no key would show it. A new cache needs the same check.

## Django internals this code depends on (re-audit on every Django release)

`names_to_path`, `trim_joins`, `JoinPromoter` (reimplemented in `lazy/resolve.py` and `lazy/build.py`); the closures in
`SQLCompiler.get_related_selections` (matched by *code object* in `specs._setter_codes`; a test
fails if Django reshapes them); `Query` attributes in `shape.query_shape` /
`execute.compile_fingerprint`; `ModelState` fields (`hydration._build_state_proto`);
`QuerySet._fetch_all`'s chunked-fetch detection (`iterables._FETCH_ALL_CHUNKED`);
`ModelIterable`/`ValuesIterable` `__iter__` bodies (mirrored, not wrapped).
`psycopg_any.BaseTzLoader` on 5.2 and 6.0 (`tzloader.py`, ADR 0022: goes when 6.0 and 5.2 do).
`_PyDict_NewPresized` is a private CPython API, declared in `src/ffi.rs` because PyO3 dropped it: check
that a new Python still exports it (the `abi3` feature and Windows builds use plain `PyDict::new`).

## Conventions

- Module boundaries: names used outside their module have no leading underscore; leading
  underscore means module-private. Don't import underscored names across modules.
- Tests compare against stock, not hand-written expectations: use
  `helpers.assert_same_as_stock` / `with stock():` and `fuzz_helpers.differential`.
- `conftest.py` clears `SHAPE_CACHE` before every test; tests asserting on compiles/hit counts
  rely on it. Other memos in `lazy/` are cleared on `setting_changed`.
- `tests/unit` runs with **first-use admission** (`conftest` -> `cache.set_admission(second_sight=False)`):
  the pinned bug tests and fuzz sequences assume a shape's first run fills, and were mutation-checked
  that way (under production's second-sight admission the fuzz module catches half as many planted
  memo bugs). Production admission has its own coverage: `test_admission.py`,
  `test_seeded_chains_second_sight`, the second-sight half of `test_retention.py`, and the bench
  gates and Django's suite, which run with the defaults.
- New cacheable query form => add it to the fuzzer's field/lookup tables, not just a unit test.
  `fuzz_helpers.TARGETS` (book / gadget / pgthing) hold the value pools. Random chains rarely build
  the exact collision a bug needs (e.g. `IN [0, 0.0]`), so pin each found bug as its own test and
  **mutation-check it**: reintroduce the bug and confirm the test fails (several first drafts of
  mine passed with the bug present). Minimise a failing sweep by dropping earlier chains while the
  mismatch persists - failures usually need a specific *sequence* of warm-cache queries.
- `ConversionPlan.native` (a Rust `ParsedPlan`) is passed in place of `ops`; `helpers` is then ignored.
- Rust: `Cargo.lock` pins `indexmap` 2.7.x (older stable cargo). `#[pyclass(frozen)]` + `Py<..>` fields
  for anything cached on the Python side. Both default and `--features abi3` builds must pass clippy.
- Don't commit `target/`, `.cache/`, `*.so` (already ignored).

## Things that bit before

- **A lazy chain that never verifies is silent, not wrong.** `_lazy_fill` compares the lazy shape to
  Django's `query_shape()`; a mismatch puts the chain in `_LAZY_LEFT` and stock serves it forever. Output
  stays correct, so only a *realization spy* notices (`tests/unit/test_lazy_get.py::test_no_query_is_realized`).
  Example: `Query.chain()` resets `used_aliases` on every clone, so `_lazy_build` clears `used` at the start
  of every op - without that, `filter(..).order_by()[:n]` (and so every `get()`) fell back to stock.
- **Routers see every `qs.db`.** `db_for_read` is observable (Django's suite asserts it is called once). The
  lazy fill and `count()/exists()` paths resolve the alias once and pin it on the scratch queryset
  (`_lazy_fill`, `_realize_pinned`); never read `qs.db` twice for one evaluation.
- **Version-gated stock behaviour.** `first()/last()` honour a bare `order_by()` only on Django >= 6.1. The
  fuzzer's empty ordering found it on 5.2/6.0 - run the matrix venvs before committing lazy changes.
- **Unordered queries are nondeterministic on Postgres** (OFFSET windows, join plans after ANALYZE).
  `fuzz_helpers.differential` forgives a mismatch only when *stock disagrees with itself* on a rerun; never
  re-run the mint side (warm) to excuse a mismatch, that hides first-use bugs.
- **Fuzzer teeth.** Every fuzz target has been mutation-checked: a `==`-keyed param memo is killed by the
  JSON / annotation-value tests; recording a `FilteredRelation` as a lazy annotate op is killed by all six
  `test_filtered_relation_*` tests plus the seeded chains. Removing `shape.py`'s `_filtered_relations` guard
  alone is *not* detectable and is harmless: the execute path regenerates SQL from the live query, so FR
  conditions missing from a shape key can't leak (the guards are defence in depth). Only the lazy layer
  reuses cached SQL text, and only `lazy/record.py`'s FilteredRelation check keeps FR out of it.
- **Frame gates can't see everything.** `tests/bench/test_forms.py` pins mint/stock Python frames for ~45
  query forms (including the ones that fall back) on SQLite and Postgres. Wasted work that costs time but
  few frames (e.g. nested `annotate` inside stock `values(**expr)`) needs a spy test instead
  (`test_values_with_expressions_skips_the_lazy_annotate_path`).
- **Cache-key helpers are on the hot path.** `_exact_expr_key` runs per evaluation; it caches its result on
  the expression stamped with `id(obj)` (copies get new ids, so a `resolve_expression()` copy never
  inherits a stale key). Keep leaf-type tests first in that function: the walk, not the dict lookup, is the cost.
- **Instruction counts are noisy at startup scale** (~1e9 instr of interpreter startup vs ~1e5 per query):
  `instructions.py` runs the small config twice and marks a workload `reliable: false` when the delta is
  not 5x the run-to-run wobble; `--compare` skips unreliable entries.

- **Django caches classes built at first use.** A relation descriptor caches its manager class
  (`related_manager_cls`); one built before `install()` came from the unwrapped factory, so wrapping the factory
  alone missed it (reverse-FK `add()`/`set()` ran mint code inside the write). `install()` also wraps the classes
  already cached (`mode.cached_manager_classes`), and `uninstall()` unwraps them.

- **A JOIN's ON clause is more than its columns.** A relation can add its own condition
  (`get_extra_restriction()`: GenericRelation's content type, a custom ForeignObject). `join_spec()` keys
  joins by columns, so `shape.plain_joins()` refuses any join whose relation overrides it; without that,
  `filter(ascendants=x)` then `filter(descendants=x)` (no join columns, opposite ON clauses) shared SQL.
  Django's suite found it (`foreign_object.test_empty_join`); `tests/unit/test_join_restrictions.py` pins it.
  The join conditions must also be *in every key* that serves SQL: the `count()`/`exists()` keys sliced
  `join_spec()` out, and a self-relation (`parent` = `parent_id = T2.id`, `children` = `id = T2.parent_id`)
  has the same where tree and alias names either way, so one served the other's SQL
  (`tests/unit/test_self_join_keys.py`). Don't slice a shape for a key without asking what the dropped
  positions decide.
- **An alias in `alias_map` is not a JOIN in the SQL.** The FROM clause skips aliases whose refcount is
  0, and `join_spec()` doesn't key refcounts. `values_list("author_id")` leaves a trimmed author join
  at refcount 0; an annotation masked out of the SELECT (`annotate().values()`, `alias()`) over
  `author__...` references it. Only selected annotations were keyed, so the two shared SQL.
  `query_shape()` now keys masked annotations as `(alias, sig, None)`. `count()`/`exists()` go further:
  `get_aggregation()` drops the unused annotation but keeps its join referenced, so the aggregation
  query's own key (`single._single_shape`) keys the refcounts directly
  (`tests/unit/test_masked_annotation_keys.py`). Anything that holds a refcount must be in the key.
- **A lookup can write its SQL from its value.** Filling a shape compares params, so the next value is the
  one that gets the wrong SQL: `contains` on a date range casts a date but not a range, and a project's own
  lookup can do anything (wrong rows, no error). `shape.sql_trust()` caches only lookups whose methods are
  Django core's or contrib.postgres's (those also key the value's type); any other class that defines a
  method runs stock, GeoDjango's included. Read a lookup's SQL methods before trusting its module
  (`tests/unit/test_lookup_trust.py`, `test_postgres_types.py`).
- **Related managers mirror stock's known-related step per Django version.** 6.1 skips a row whose FK
  column is deferred; 5.2/6.0 load it (a query per row). `iterables._SKIP_DEFERRED_KNOWN` reads which from
  stock's source. The fuzzer starts 20% of chains from a related manager (`fuzz_helpers.RELATED_ROOTS`).

- **Fetch modes (Django 6.1) are per-queryset state, not SQL.** The mode is stamped on every
  instance's state and is part of the lazy cache key. FETCH_PEERS reads are served natively: one shared
  list of weakrefs per read, set on every row before it is yielded (`iterables.finish_rows` /
  `finished_rows`, also on the lazy path). FETCH_PEERS with `select_related()` goes stock: stock keeps
  one peer list per relation. Check the mode by identity against `DEFAULT_FETCH_MODE` before calling
  anything, so the default queryset pays no call. `tests/unit/test_fetch_modes.py`; the fuzzer has a
  `fetch_mode` step and a `touch` terminal that runs the later lazy load.

## Accepted differences

Internal state that differs from stock but that no code can observe. Add to this list only with the
reason nothing can see it; anything that can be seen is a bug.

- **`_state.fields_cache` may be absent where stock has an empty dict.** Stock's `Model.__init__` sets
  each non-null FK column through `ForeignKeyDeferredAttribute.__set__`, whose `field.is_cached()` creates
  the dict as a side effect. dj-mint writes `__dict__` directly; the dict is created on first access
  (`ModelStateFieldsCacheDescriptor`), and pickling/copying produce the same result. Only `vars(obj._state)`
  sees it. Test helpers compare an absent `fields_cache` as `{}`.
- **`type(qs)` of a recorded chain is a subclass** of `QuerySet`, or of the project's class, and that
  class's `__subclasses__()` lists it. Code can see this one, but only by comparing types exactly:
  `isinstance()`, `__class__` (on a project's class), the class name and pickles match stock.
- **Django 5.2/6.0 on Postgres: malformed `timestamptz` text.** psycopg's C loader is laxer than its
  Python one (`1:1:1`, `03:04:05 +00`), which raises. Postgres never writes such text, so no query can tell:
  `test_tzloader.py` compares what it does write, from year 1 to 9999.

## Debugging a wrong result

1. Reproduce under `with stock():` vs mint; diff rows *and* `CaptureQueriesContext` SQL.
2. Run `tests/unit/fuzz_helpers.differential([chain, ...])` with the values involved.
3. Suspect, in order: a memo/key that isn't exact (`lazy.params._PARAMS_MEMO`, `_BUILD_MEMO`, `_LEAF_MEMO`),
   a shape key missing an input (`shape.query_shape`), a stale plan (`conversion` generation).
4. `FUZZ_TRACE=1 pytest tests/unit/test_fuzz.py` prints the traceback behind each "EXC" outcome.
5. `SHAPE_CACHE.clear()` + `lazy._forget_lazy_shapes()` to rule caching in or out.
