#!/usr/bin/env python3
"""
django_orm_bench.py - where does Django spend time turning SQL rows into model instances?

Layers measured (per workload), cheapest to most expensive:

  raw_cursor    execute the compiled SQL, fetchall(). No converters, no ORM objects.
  values_list   + Django's per-column converters (datetime/decimal/uuid/json parsing), tuples out.
  values        + dict per row.
  list_qs       full pipeline: list(qs). The number you care about.
  iterator      list(qs.iterator(chunk_size=2000)).

Hydration-only (rows pre-fetched once, so the DB and converters are out of the picture):

  from_db_loop  [Model.from_db(db, names, row) for row in rows]  -> stock Model.__init__ + _state
  fast_new_loop PROTOTYPE ceiling: Model.__new__ + __dict__.update + _state. Skips __init__,
                pre_init/post_init signals and from_db overrides. This is an UPPER BOUND on what a
                "fast path" can win, not a safe drop-in (see the caveats printed with results).

If dj_mint is importable, the dj-mint columns run the same calls with dj_mint.install() active -
what an app with "dj_mint" in INSTALLED_APPS runs (the lazy layer, the shape cache, Rust rows).
Stock columns run with it uninstalled. The diagnostic loops below show only with --verbose:
  rust_hydrate_loop hydration only, in Rust (pre-fetched rows, post-converter).
  fast_iter_py    end to end, Python hydration loop (converters kept, hydration replaced).
  fast_iter_rust  end to end, Rust hydration loop (converters kept, hydration replaced).
  rust_fetch_loop end to end, raw driver rows -> Rust decode + hydrate (converters skipped).

If --djox is passed (needs the djox package):
  djox_list       list(qs.using('djox')) on a second db alias with djox's engine.

Typical use
-----------
  pip install django
  python django_orm_bench.py                       # SQLite in-memory, built-in models
  python django_orm_bench.py --rows 50000 --json before.json
  # ...apply your patch / swap in your Rust backend (e.g. djox), then:
  python django_orm_bench.py --rows 50000 --json after.json
  python django_orm_bench.py --compare before.json after.json

Your own models / database (the numbers that actually matter):
  python django_orm_bench.py --settings myproj.settings --model shop.Order --rows 20000

Postgres for the built-in models:
  python django_orm_bench.py --db-url postgres://user:pw@localhost:5432/benchdb
  (needs psycopg; the script creates and drops its own tables)

Profile one variant:
  python django_orm_bench.py --profile wide/list_qs
  just profile wide/mint_list                      # flamegraph with Rust, CPython and SQLite frames
"""

import argparse
import cProfile
import gc
import io
import json
import os
import platform
import pstats
import random
import statistics
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import unquote, urlparse

BASELINE = "list_qs"
VARIANT_ORDER = [
    "raw_cursor",
    "values_list",
    "values",
    "values_list_fast",
    "values_fast",
    "list_qs",
    "mint_list",
    "iterator",
    "mint_iterator",
    "mint_values_list",
    "mint_values",
    "qs_count",
    "mint_count",
    "qs_exists",
    "mint_exists",
    "from_db_loop",
    "fast_new_loop",
    "rust_hydrate_loop",
    "rust_fetch_loop",
    "fast_iter_py",
    "fast_iter_rust",
    "djox_list",
]

# Display names: the shipped dj-mint iterables get labels matching their class
# names so the table maps onto the package API without explanation.
LABELS = {
    "list_qs": "list(qs)",
    "iterator": "qs.iterator()",
    "values_list": "values_list()",
    "values": "values()",
    "values_list_fast": "MintValuesListIterable only",
    "values_fast": "MintValuesIterable only",
    "rust_fetch_loop": "MintModelIterable only",
    "fast_iter_py": "hydrate only (python)",
    "fast_iter_rust": "hydrate only (rust)",
    "rust_hydrate_loop": "rust hydrate only",
    "from_db_loop": "from_db() loop",
    "fast_new_loop": "__new__+dict.update",
    "raw_cursor": "raw cursor",
    "djox_list": "djox list(qs)",
    "mint_list": "dj-mint list(qs) [install()]",
    "mint_iterator": "dj-mint qs.iterator() [install()]",
    "mint_values_list": "dj-mint values_list() [install()]",
    "mint_values": "dj-mint values() [install()]",
    "qs_count": "qs.count()",
    "mint_count": "dj-mint qs.count() [install()]",
    "qs_exists": "qs.exists()",
    "mint_exists": "dj-mint qs.exists() [install()]",
}

# count()/exists() don't return rows: they run unsliced, so --rows only reaches them through a
# workload's filter. They are timed once per workload (at the first --rows) in their own table.
WHOLE_QUERY = ("qs_count", "mint_count", "qs_exists", "mint_exists")

# (row label, django variant, dj-mint variant, djox variant) for the main tables and the summary.
ROW_TABLE = [
    ("list(qs)", "list_qs", "mint_list", "djox_list"),
    ("qs.iterator()", "iterator", "mint_iterator", None),
    ("values_list()", "values_list", "mint_values_list", None),
    ("values()", "values", "mint_values", None),
]
WHOLE_TABLE = [
    ("qs.count()", "qs_count", "mint_count"),
    ("qs.exists()", "qs_exists", "mint_exists"),
]


def installed(fn):
    """Mark a variant to run with dj_mint.install() active (and stock variants without it)."""
    fn.installed = True
    return fn


def run_batch(fn, number):
    """Call fn `number` times; install dj_mint around the calls for an installed() variant.
    Returns elapsed seconds for the calls alone (install/uninstall is outside the timing)."""
    mint = getattr(fn, "installed", False)
    if mint:
        import dj_mint

        dj_mint.install()
    try:
        t0 = time.perf_counter()
        for _ in range(number):
            fn()
        return time.perf_counter() - t0
    finally:
        if mint:
            dj_mint.uninstall()


def call(fn):
    """One call of a variant, installed or not, returning its result."""
    if not getattr(fn, "installed", False):
        return fn()
    import dj_mint

    dj_mint.install()
    try:
        return fn()
    finally:
        dj_mint.uninstall()


# What users actually get from the library vs stock equivalents. Everything else
# is a diagnostic ceiling - useful while developing, noise otherwise.
MAIN_VARIANTS = [
    "list_qs",
    "iterator",
    "djox_list",
    "rust_fetch_loop",
    "values_list",
    "values_list_fast",
    "values",
    "values_fast",
]


# --------------------------------------------------------------------------- setup


def setup_django(args):
    import django
    from django.conf import settings

    if args.settings:
        os.environ["DJANGO_SETTINGS_MODULE"] = args.settings
        sys.path.insert(0, os.getcwd())
        django.setup()
        return

    databases = {}
    if args.db_url:
        u = urlparse(args.db_url)
        db = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": u.path.lstrip("/"),
            "USER": u.username or "",
            "PASSWORD": u.password or "",
            "HOST": unquote(u.hostname or ""),  # %2Ftmp -> /tmp (Unix socket)
            "PORT": str(u.port or ""),
        }
        databases["default"] = db
        if args.djox:
            databases["djox"] = {**db, "ENGINE": "djox.backends.postgresql"}
    else:
        name = ":memory:"
        if args.djox:
            # djox runs on its own connections; an in-memory DB wouldn't be shared.
            import tempfile

            name = os.path.join(tempfile.mkdtemp(prefix="orm_bench_"), "bench.sqlite3")
        databases["default"] = {"ENGINE": "django.db.backends.sqlite3", "NAME": name}
        if args.djox:
            databases["djox"] = {**databases["default"], "ENGINE": "djox.backends.sqlite3"}

    settings.configure(
        DATABASES=databases,
        INSTALLED_APPS=["djox"] if args.djox else [],
        USE_TZ=True,
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        SECRET_KEY="bench",
    )
    django.setup()


def build_models():
    from django.db import models

    class Author(models.Model):
        name = models.CharField(max_length=100)

        class Meta:
            app_label = "orm_bench"

    class Narrow(models.Model):
        a = models.IntegerField()
        b = models.CharField(max_length=20)

        class Meta:
            app_label = "orm_bench"

    class Wide(models.Model):
        author = models.ForeignKey(Author, on_delete=models.CASCADE)
        title = models.CharField(max_length=100)
        slug = models.CharField(max_length=50)
        body = models.TextField()
        views = models.IntegerField()
        score = models.FloatField()
        price = models.DecimalField(max_digits=10, decimal_places=2)
        active = models.BooleanField()
        created = models.DateTimeField()
        published = models.DateField()
        token = models.UUIDField()
        data = models.JSONField()

        class Meta:
            app_label = "orm_bench"

    return Author, Narrow, Wide


def seed(connection, Author, Narrow, Wide, n):
    with connection.schema_editor() as ed:
        for m in (Author, Narrow, Wide):
            ed.create_model(m)

    authors = Author.objects.bulk_create([Author(name=f"author {i}") for i in range(50)])
    Narrow.objects.bulk_create([Narrow(a=i, b=f"row {i}") for i in range(n)], batch_size=2000)
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    Wide.objects.bulk_create(
        [
            Wide(
                author=authors[i % len(authors)],
                title=f"title {i}",
                slug=f"slug-{i}",
                body="lorem ipsum " * 8,
                views=i,
                score=i / 7,
                price=Decimal(i % 1000) / 10,
                active=bool(i % 2),
                created=base + timedelta(seconds=i),
                published=date(2024, 1, 1) + timedelta(days=i % 365),
                token=uuid.UUID(int=i + 1),
                data={"i": i, "tags": ["a", "b"]},
            )
            for i in range(n)
        ],
        batch_size=1000,
    )


def teardown(connection, Author, Narrow, Wide):
    with connection.schema_editor() as ed:
        for m in (Wide, Narrow, Author):
            ed.delete_model(m)


# ------------------------------------------------------------------- variants


def concrete_attnames(model):
    return [f.attname for f in model._meta.concrete_fields]


def make_variants(model, n, db, select_related=None, filter_kwargs=None, annotate_kwargs=None):
    """Return {variant_name: zero-arg callable} for one workload.

    `filter_kwargs`/`annotate_kwargs` are optional callables n -> {kwargs}
    applied via .filter()/.annotate() to every timed queryset and the
    pre-fetched rows, so filtered/annotated workloads exercise the same
    pipeline layers as unfiltered ones.
    """
    from django.db import connections
    from django.db.models.base import ModelState

    attnames = concrete_attnames(model)

    def qs():
        q = model._default_manager.using(db).order_by("pk")
        if select_related:
            q = q.select_related(*select_related)
        if filter_kwargs:
            q = q.filter(**filter_kwargs(n))
        if annotate_kwargs:
            q = q.annotate(**annotate_kwargs(n))
        return q

    def sliced(q):
        return q[:n]

    # Fetch once, outside timing, for the hydration-only loops. Uses the
    # values_list path so Django's converters have already been applied.
    rq = model._default_manager.using(db).order_by("pk")
    if filter_kwargs:
        rq = rq.filter(**filter_kwargs(n))
    if annotate_kwargs:
        rq = rq.annotate(**annotate_kwargs(n))
    rows = list(sliced(rq.values_list(*attnames)))
    conn = connections[db]

    def raw_cursor():
        sql, params = sliced(qs().values_list(*attnames)).query.sql_with_params()
        with conn.cursor() as c:
            c.execute(sql, params)
            return c.fetchall()

    def values_list():
        return list(sliced(qs().values_list(*attnames)))

    def values():
        return list(sliced(qs().values(*attnames)))

    def list_qs():
        return list(sliced(qs()))

    def qs_count():
        return qs().count()

    def qs_exists():
        return qs().exists()

    def iterator():
        return list(sliced(qs()).iterator(chunk_size=2000))

    def from_db_loop():
        from_db = model.from_db
        return [from_db(db, attnames, r) for r in rows]

    def fast_new_loop():
        new = model.__new__
        out = []
        append = out.append
        for r in rows:
            obj = new(model)
            d = obj.__dict__
            d.update(zip(attnames, r))
            st = ModelState()
            st.adding = False
            st.db = db
            d["_state"] = st
            append(obj)
        return out

    variants_extra = {}
    try:
        import dj_mint
    except ImportError:
        dj_mint = None
    if dj_mint is not None:
        # What an app with dj_mint installed runs: the same calls as the stock variants,
        # timed with dj_mint.install() active (see run_batch()).
        variants_extra.update(
            mint_list=installed(lambda: list(sliced(qs()))),
            mint_iterator=installed(lambda: list(sliced(qs()).iterator(chunk_size=2000))),
            mint_values_list=installed(lambda: list(sliced(qs().values_list(*attnames)))),
            mint_values=installed(lambda: list(sliced(qs().values(*attnames)))),
            mint_count=installed(lambda: qs().count()),
            mint_exists=installed(lambda: qs().exists()),
        )
        reason = dj_mint.ineligible_reason(
            qs(), allow_select_related=bool(select_related), allow_annotations=True
        )
        if reason:
            print(f"note: dj_mint fast path not eligible for {model.__name__}: {reason}")
        else:
            fetch_mode = qs()._fetch_mode

            def rust_hydrate_loop():
                return dj_mint.hydrate_rows(model, rows, db, attnames, fetch_mode=fetch_mode)

            def end_to_end(iterable_cls):
                def run():
                    q = sliced(qs())
                    q._iterable_class = iterable_cls
                    return list(q)

                return run

            if select_related:
                variants_extra |= {
                    "fast_iter_rust": end_to_end(dj_mint.iterables.HydrateOnlyModelIterable),
                    "rust_fetch_loop": end_to_end(dj_mint.MintModelIterable),
                }
            else:

                def values_list_fast():
                    q = sliced(qs().values_list(*attnames))
                    q._iterable_class = dj_mint.MintValuesListIterable
                    return list(q)

                def values_fast():
                    q = sliced(qs().values(*attnames))
                    q._iterable_class = dj_mint.MintValuesIterable
                    return list(q)

                variants_extra |= {
                    "values_list_fast": values_list_fast,
                    "values_fast": values_fast,
                    "rust_hydrate_loop": rust_hydrate_loop,
                    "fast_iter_py": end_to_end(dj_mint.iterables.HydrateOnlyPyModelIterable),
                    "fast_iter_rust": end_to_end(dj_mint.iterables.HydrateOnlyModelIterable),
                    "rust_fetch_loop": end_to_end(dj_mint.MintModelIterable),
                }

    variants = {
        "raw_cursor": raw_cursor,
        "values_list": values_list,
        "values": values,
        "list_qs": list_qs,
        "iterator": iterator,
        "qs_count": qs_count,
        "qs_exists": qs_exists,
    }
    if "djox" in connections:

        def djox_list():
            q = model._default_manager.using("djox").order_by("pk")
            if select_related:
                q = q.select_related(*select_related)
            if filter_kwargs:
                q = q.filter(**filter_kwargs(n))
            if annotate_kwargs:
                q = q.annotate(**annotate_kwargs(n))
            return list(sliced(q))

        variants["djox_list"] = djox_list
    if not select_related:  # the hydration-only loops don't model related-object construction
        variants["from_db_loop"] = from_db_loop
        variants["fast_new_loop"] = fast_new_loop
    variants.update(variants_extra)
    return variants, attnames, rows


def check_correctness(model, variants, attnames):
    """The fast prototype must produce the same field values as the stock path."""
    a = variants["from_db_loop"]()
    b = variants["fast_new_loop"]()
    assert len(a) == len(b)
    for x, y in zip(a, b):
        for k in attnames:
            assert x.__dict__[k] == y.__dict__[k], f"mismatch on {k}"
    return len(a)


def _same_instance(a, b, name, seen, drop=()):
    """Structural equality for a model instance, following fields_cache."""
    assert type(b) is type(a), f"{name}: {type(b)} vs {type(a)}"
    da = {k: v for k, v in a.__dict__.items() if k != "_state" and k not in drop}
    db_ = {k: v for k, v in b.__dict__.items() if k != "_state" and k not in drop}
    assert da == db_, f"{name}: field values differ"
    sa = {k: v for k, v in a._state.__dict__.items() if k != "fields_cache"}
    sb = {k: v for k, v in b._state.__dict__.items() if k != "fields_cache"}
    assert sa == sb, f"{name}: _state differs: {sa} vs {sb}"
    ca, cb = a._state.fields_cache, b._state.fields_cache
    assert set(ca) == set(cb), f"{name}: cache keys {set(ca)} vs {set(cb)}"
    for k in ca:
        va, vb = ca[k], cb[k]
        if (id(a), id(va)) in seen:
            continue
        seen.add((id(a), id(va)))
        if va is None:
            assert vb is None, f"{name}: cache[{k}] None mismatch"
        else:
            _same_instance(va, vb, name, seen)


def check_fast_variants(model, variants, drop_attrs=()):
    """Every dj_mint variant must produce instances indistinguishable from
    stock ones. `drop_attrs` are __dict__ keys ignored in the comparison of
    the hydration-only loop (rust_hydrate_loop hydrates pre-fetched base
    columns - annotation attrs aren't in scope for it)."""
    stock = variants["list_qs"]()
    checked = []
    for name in (
        "mint_list",
        "mint_iterator",
        "rust_hydrate_loop",
        "fast_iter_py",
        "fast_iter_rust",
        "rust_fetch_loop",
    ):
        if name not in variants:
            continue
        got = call(variants[name])
        assert len(got) == len(stock), f"{name}: {len(got)} rows vs {len(stock)}"
        drop = drop_attrs if name == "rust_hydrate_loop" else ()
        for a, b in zip(stock, got):
            _same_instance(a, b, name, set(), drop)
        checked.append(name)
    for name, stock_name in (
        ("mint_values_list", "values_list"),
        ("mint_values", "values"),
        ("mint_count", "qs_count"),
        ("mint_exists", "qs_exists"),
        ("values_list_fast", "values_list"),
        ("values_fast", "values"),
    ):
        if name not in variants or stock_name not in variants:
            continue
        # Twice: an install()ed shape is cached on its second use, so the second call is the
        # cached path.
        for _ in range(2):
            assert call(variants[name]) == variants[stock_name](), f"{name}: output differs"
        checked.append(name)
    return checked


def check_query_count(variants, db):
    from django.db import connections
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connections[db]) as ctx:
        variants["list_qs"]()
    return len(ctx.captured_queries)


# -------------------------------------------------------------------- timing


def calls_per_sample(fn, min_sample_s):
    """How many calls make one sample last at least min_sample_s (like timeit's autorange)."""
    number = 1
    while True:
        if run_batch(fn, number) >= min_sample_s:
            return number
        number *= 2


def time_interleaved(fns, repeats, warmup, no_gc, min_sample_s):
    """Per-call times for each of fns ({name: callable}), as lists of `repeats` samples.

    Each sample averages a batch of calls, so a sub-millisecond query isn't
    dominated by timer and scheduling jitter, and the variants take turns
    round by round, so drift over the run (thermals, DB caches, other load)
    affects them all equally instead of whichever ran last. The order is
    shuffled every round so no variant always runs right after the same
    neighbour (e.g. one that leaves the GC or the connection in a given state).
    """
    for fn in fns.values():
        run_batch(fn, warmup)
    numbers = {name: calls_per_sample(fn, min_sample_s) for name, fn in fns.items()}
    times = {name: [] for name in fns}
    order = list(fns)
    shuffle = random.Random(0).shuffle
    for _ in range(repeats):
        shuffle(order)
        for name in order:
            fn, number = fns[name], numbers[name]
            gc.collect()
            if no_gc:
                gc.disable()
            dt = run_batch(fn, number)
            if no_gc:
                gc.enable()
            times[name].append(dt / number)
    return times


def summarize(times, n):
    med = statistics.median(times)
    mad = statistics.median([abs(t - med) for t in times])
    return {
        "min_ms": min(times) * 1e3,
        "median_ms": med * 1e3,
        "mad_ms": mad * 1e3,
        "us_per_row": med / n * 1e6,
        "repeats": len(times),
        "rows": n,
        "samples_ms": [t * 1e3 for t in times],
    }


def paired_ratios(base, other):
    """Per-round ratios base/other: how many times faster `other` is than `base` in each round.
    time_interleaved() runs every variant once per round, so pairing samples from the same
    round cancels drift that affects both (database latency, CPU frequency, background load)."""
    return [b / o for b, o in zip(base["samples_ms"], other["samples_ms"], strict=True)]


def paired_ratio(base, other):
    """The median per-round ratio."""
    return statistics.median(paired_ratios(base, other))


def speedup(base, other):
    """(median per-round ratio, within_noise). Within noise: the middle half of the per-round
    ratios reaches both sides of 1.0, so the rounds don't agree which side is faster."""
    rs = sorted(paired_ratios(base, other))
    q1, q3 = rs[len(rs) // 4], rs[(3 * len(rs)) // 4]
    return statistics.median(rs), q1 <= 1.0 <= q3


def fmt_speedup(base, other):
    """'1.26x', or '~1.02x' when the difference is within noise."""
    ratio, noise = speedup(base, other)
    return f"{'~' if noise else ''}{ratio:.2f}x"


LEGEND = """\
How to read the tables
  speedup  how many times faster than stock Django: 2.00x = half the time, 0.80x = slower.
           The median of per-round ratios (variants are interleaved round by round), so it
           can differ a little from django ms / dj-mint ms.
  ~        within noise: across rounds the ratio fell on both sides of 1.00x.
  -        not measured for this workload.
  dj-mint columns run with dj_mint.install() active, as an app with it in INSTALLED_APPS;
  django columns run with it uninstalled. --verbose adds the per-layer diagnostic loops."""


def flamegraph(name, fn, seconds=5):
    """Sample `fn` in a loop with chronon; nothing is timed. On macOS native frames are included
    without root. Linux can't do that from inside the process, so there it is Python frames only."""
    import shutil
    import subprocess
    from pathlib import Path

    import chronon

    native = sys.platform == "darwin"
    out = Path(".cache/profile") / name.replace("/", "-")
    out.parent.mkdir(parents=True, exist_ok=True)
    recording, svg = f"{out}.bin", f"{out}.svg"

    # run_batch() installs dj_mint for the mint_* variants; calling fn() directly profiles stock.
    run_batch(fn, 5)  # imports and the shape cache, so they aren't in the profile
    runs = max(int(seconds / (run_batch(fn, 20) / 20)), 1)
    with chronon.profile_self(recording, interval_us=1000, native=native):
        elapsed = run_batch(fn, runs)
    subprocess.run(
        [shutil.which("chronon"), "replay", recording, "-o", svg],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"{name}: {runs} runs in {elapsed:.1f}s")
    if not native:
        print(
            "Python frames only: for Rust frames on Linux use `chronon run --native -- python ...`"
        )
    print(f"flamegraph: {svg}\nrecording:  {recording} (`chronon replay` converts it)")


def _ms(v):
    """Median render: 3 decimals below 1ms so adjacent ratios reconcile -
    paired_ratio compares per-round samples, not the rounded medians."""
    return f"{v:.3f}" if v < 1 else f"{v:.2f}"


def _row(label, r, base):
    ratio = fmt_speedup(base, r) if base else "-"
    return f"  {label:<36}{_ms(r['median_ms']):>10}{r['min_ms']:>9.2f}{r['us_per_row']:>9.2f}  {ratio:>10}"


def workload_header(workload, rows_n, asked, verified):
    rows = (
        f"{rows_n} rows"
        if rows_n == asked
        else f"{rows_n} rows (--rows {asked}; the filter matches fewer)"
    )
    header = f"\n== {workload}: {rows} =="
    if verified:
        header += "  [dj-mint output verified identical to stock]"
    return header


def print_table(workload, res, verbose, verified, asked):
    base = res.get(BASELINE)
    rows_n = res[BASELINE]["rows"]
    print(workload_header(workload, rows_n, asked, verified))
    if verbose:
        print(f"  {'variant':<36}{'median ms':>10}{'min ms':>9}{'us/row':>9}  {'vs list(qs)':>10}")
        for v in VARIANT_ORDER:
            if v in res:
                print(_row(LABELS[v] if v in LABELS else v, res[v], base))
        return
    has_djox = "djox_list" in res
    head = f"  {'call':<16}{'django ms':>11}{'dj-mint ms':>12}{'speedup':>9}"
    if has_djox:
        head += f"{'djox ms':>11}{'speedup':>9}"
    print(head)
    for label, dj, mint, djox in ROW_TABLE:
        if dj not in res:
            continue
        line = f"  {label:<16}{_ms(res[dj]['median_ms']):>11}"
        if mint in res:
            line += f"{_ms(res[mint]['median_ms']):>12}{fmt_speedup(res[dj], res[mint]):>9}"
        else:
            line += f"{'-':>12}{'-':>9}"
        if has_djox:
            if djox and djox in res:
                line += f"{_ms(res[djox]['median_ms']):>11}{fmt_speedup(res[dj], res[djox]):>9}"
            else:
                line += f"{'-':>11}{'-':>9}"
        print(line)


def print_attribution(res):
    """Rough split of stock list(qs). The layers overlap in code and are separate timings, so
    the shares are normalised to 100% and indicative only."""
    need = ("raw_cursor", "values_list", "list_qs")
    if not all(k in res for k in need):
        return
    total = res["list_qs"]["median_ms"]
    db = min(res["raw_cursor"]["median_ms"], total)
    conv = max(min(res["values_list"]["median_ms"], total) - db, 0)
    hyd = max(total - max(res["values_list"]["median_ms"], db), 0)
    parts = db + conv + hyd
    print(
        f"  stock list(qs), roughly: driver+SQL {db / parts:.0%}, "
        f"column converters {conv / parts:.0%}, row->model {hyd / parts:.0%}"
    )


def print_whole_query(whole):
    """count()/exists(): one table for the run, one row per workload."""
    if not whole:
        return
    print("\n== count() / exists(): the whole query, unsliced, timed once per workload ==")
    print("  (they return no rows, so --rows doesn't change them; most scan the whole table,")
    print("   so database time dominates and small differences are noise)")
    print(
        f"  {'workload':<22}{'counted':>8}  {'call':<12}{'django ms':>11}{'dj-mint ms':>12}{'speedup':>9}"
    )
    for workload, (counted, res) in whole.items():
        for label, dj, mint in WHOLE_TABLE:
            if dj not in res:
                continue
            line = f"  {workload:<22}{counted:>8}  {label:<12}{_ms(res[dj]['median_ms']):>11}"
            if mint in res:
                line += f"{_ms(res[mint]['median_ms']):>12}{fmt_speedup(res[dj], res[mint]):>9}"
            else:
                line += f"{'-':>12}{'-':>9}"
            print(line)
            workload, counted = "", ""


def print_summary(summary, row_counts):
    """dj-mint speedup for every workload and --rows, one block per call: the whole run on one
    screen. summary: {(workload, asked_rows): res}."""
    if not summary:
        return
    workloads = list(dict.fromkeys(w for w, _ in summary))
    cols = "".join(f"{n:>9}" for n in row_counts)
    print("\n== Summary: dj-mint speedup vs stock Django, by --rows ==")
    for label, dj, mint, djox in ROW_TABLE:
        for impl, name in (("dj-mint", mint), ("djox", djox)):
            if not name or not any(name in r for r in summary.values()):
                continue
            print(f"\n  {label if impl == 'dj-mint' else label + ' (djox)':<22}{cols}")
            for w in workloads:
                cells = ""
                for n in row_counts:
                    r = summary.get((w, n))
                    cells += (
                        f"{fmt_speedup(r[dj], r[name]) if r and dj in r and name in r else '-':>9}"
                    )
                print(f"  {w:<22}{cells}")


# ------------------------------------------------------------------- compare


def compare(a_path, b_path, threshold):
    """A change is only called real if it beats BOTH the in-run noise (MAD) and a minimum effect size
    measured on best-of-N. Run each side 2-3 times, alternating, and keep the best file for each side:
    run-to-run drift on a busy machine is larger than the in-run spread."""
    a, b = json.load(open(a_path)), json.load(open(b_path))
    print(f"before: Django {a['meta']['django']} / {a['meta']['vendor']} / {a['meta']['label']}")
    print(f"after : Django {b['meta']['django']} / {b['meta']['vendor']} / {b['meta']['label']}")
    if a["meta"]["rows"] != b["meta"]["rows"] or a["meta"]["vendor"] != b["meta"]["vendor"]:
        print("WARNING: rows or database differ between runs; ratios are not comparable.")
    print(f"(effect threshold: {threshold:.0%} on min time)")
    print(f"\n{'workload/variant':<30}{'before ms':>10}{'after ms':>10}{'speedup':>9}  verdict")
    for key in sorted(a["results"]):
        if key not in b["results"]:
            continue
        x, y = a["results"][key], b["results"][key]
        sp = x["median_ms"] / y["median_ms"]
        noise = 2 * (x["mad_ms"] + y["mad_ms"])
        rel_min = (x["min_ms"] - y["min_ms"]) / x["min_ms"]
        real = abs(x["median_ms"] - y["median_ms"]) > noise and abs(rel_min) > threshold
        verdict = "within noise" if not real else ("FASTER" if rel_min > 0 else "SLOWER")
        print(f"{key:<30}{x['median_ms']:>10.2f}{y['median_ms']:>10.2f}{sp:>8.2f}x  {verdict}")


# ---------------------------------------------------------------------- main


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--rows",
        default="100,10000",
        help="comma-separated row counts to benchmark (default 100,10000)",
    )
    p.add_argument("--repeats", type=int, default=15)
    p.add_argument("--warmup", type=int, default=3)
    p.add_argument(
        "--min-sample-ms",
        type=float,
        default=20,
        help="each sample times enough calls to last at least this long (default 20)",
    )
    p.add_argument(
        "--no-gc", action="store_true", help="disable the GC while timing (isolates pure CPU cost)"
    )
    p.add_argument("--settings", help="your Django settings module (use your own database)")
    p.add_argument(
        "--model", help="app_label.Model to benchmark from your own database (needs --settings)"
    )
    p.add_argument("--db-url", help="postgres://user:pw@host:port/db for the built-in models")
    p.add_argument(
        "--djox",
        action="store_true",
        help="also run the workloads through djox (adds a 'djox' db alias)",
    )
    p.add_argument("--json", help="write results to this file")
    p.add_argument(
        "--label", default="", help="free-text label stored in the JSON (e.g. 'patched')"
    )
    p.add_argument("--profile", help="workload/variant to cProfile, e.g. wide/list_qs")
    p.add_argument(
        "--flamegraph",
        help="workload/variant to sample with chronon instead of benchmarking (`just profile`)",
    )
    p.add_argument(
        "--verbose", action="store_true", help="show all diagnostic variants in one table"
    )
    p.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    p.add_argument(
        "--threshold",
        type=float,
        default=0.10,
        help="minimum relative change to call real in --compare",
    )
    args = p.parse_args()

    if args.compare:
        compare(*args.compare, args.threshold)
        return
    row_counts = [int(x) for x in str(args.rows).split(",")]

    if args.model and not args.settings:
        p.error("--model requires --settings")

    setup_django(args)
    from django.db import connection

    workloads = {}
    built = None
    if args.model:
        from django.apps import apps

        model = apps.get_model(args.model)
        workloads[f"custom:{args.model}"] = (model, None, None, None)
    else:
        built = build_models()
        Author, Narrow, Wide = built
        if args.djox:
            # djox's AppConfig.ready() ran at django.setup(), before these models
            # existed, so switch them over by hand.
            from djox.install import use_djox

            for m in built:
                use_djox(m)
        seed(connection, *built, max(row_counts))
        from django.db.models import Avg, Count, Sum

        workloads = {
            "narrow": (Narrow, None, None, None),
            "wide": (Wide, None, None, None),
            "wide+select_related": (Wide, ["author"], None, None),
            # Filtered workloads exercise dj_mint's lazy spec/build/params
            # path. `wide+filter`/`wide+filter-join` keep the result small at
            # every --rows value so fixed per-query overhead dominates;
            # `wide+filter-scan` checks a filter doesn't hurt the
            # row-dominated path.
            "wide+filter": (Wide, None, lambda n: {"views__gte": n - 10}, None),
            "wide+filter-join": (Wide, None, lambda n: {"author__name": "author 7"}, None),
            "wide+filter-scan": (Wide, None, lambda n: {"views__gte": 0}, None),
            # Annotated workloads: an aggregate over the FK join (LOUTER +
            # GROUP BY) and over a base column. (orm_bench isn't an installed
            # app, so reverse relations don't resolve - forward hops only.)
            "wide+annotate": (Wide, None, None, lambda n: {"n": Count("author__name")}),
            "wide+annotate-sum": (Wide, None, None, lambda n: {"s": Sum("views")}),
        }

    if args.flamegraph:
        try:
            wname, _, vname = args.flamegraph.rpartition("/")
            if wname not in workloads:
                p.error(f"unknown workload {wname!r}, choose from: {', '.join(workloads)}")
            model, sr, fkw, akw = workloads[wname]
            variants, _, _ = make_variants(model, row_counts[0], "default", sr, fkw, akw)
            if vname not in variants:
                p.error(f"unknown variant {vname!r}, choose from: {', '.join(variants)}")
            flamegraph(args.flamegraph, variants[vname])
        finally:
            if built:
                teardown(connection, *built)
        return

    # Without --verbose only the variants the tables show are timed (plus raw_cursor for the
    # rough split of list(qs)); the diagnostic loops would only cost run time.
    shown = {v for row in ROW_TABLE for v in row[1:] if v} | set(WHOLE_QUERY) | {"raw_cursor"}
    results = {}
    whole = {}
    summary = {}
    print(LEGEND)
    try:
        for n in row_counts:
            for name, (model, sr, fkw, akw) in workloads.items():
                wname = f"{name} ({n} rows)" if len(row_counts) > 1 else name
                variants, attnames, rows = make_variants(model, n, "default", sr, fkw, akw)
                if not len(rows):
                    print(f"{wname}: no rows, skipping")
                    continue
                if "fast_new_loop" in variants:
                    check_correctness(model, variants, attnames)
                verified = bool(check_fast_variants(model, variants, set(akw(n)) if akw else ()))
                qc = check_query_count(variants, "default")
                if qc != 1:
                    print(
                        f"note: {wname} list_qs ran {qc} queries (expected 1); results include that cost"
                    )

                # count()/exists() don't depend on --rows: time them once, at the first.
                timed_whole = n == row_counts[0]
                names = [
                    v
                    for v in VARIANT_ORDER
                    if v in variants
                    and (args.verbose or v in shown)
                    and (timed_whole or v not in WHOLE_QUERY)
                ]
                for vname in names:
                    if args.profile == f"{wname}/{vname}":
                        pr = cProfile.Profile()
                        pr.enable()
                        run_batch(variants[vname], max(args.repeats // 3, 3))
                        pr.disable()
                        s = io.StringIO()
                        pstats.Stats(pr, stream=s).sort_stats("tottime").print_stats(18)
                        print(s.getvalue())
                times = time_interleaved(
                    {v: variants[v] for v in names},
                    args.repeats,
                    args.warmup,
                    args.no_gc,
                    args.min_sample_ms / 1e3,
                )
                res = {v: summarize(times[v], len(rows)) for v in names}
                for vname, r in res.items():
                    results[f"{wname}/{vname}"] = r
                summary[(name, n)] = res
                if timed_whole:
                    whole[name] = (variants["qs_count"](), res)
                print_table(name, res, args.verbose, verified, n)
                print_attribution(res)
    finally:
        if built:
            teardown(connection, *built)

    print_whole_query(whole)
    if len(row_counts) > 1:
        print_summary(summary, row_counts)
    print("\nBenchmark numbers can fluctuate and are dependent on lots of factors.")

    if args.json:
        import django

        meta = {
            "django": django.get_version(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "vendor": connection.vendor,
            "rows": row_counts,
            "repeats": args.repeats,
            "min_sample_ms": args.min_sample_ms,
            "no_gc": args.no_gc,
            "label": args.label,
        }
        json.dump({"meta": meta, "results": results}, open(args.json, "w"), indent=2)
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
