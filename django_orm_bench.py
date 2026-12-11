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

If dj_mint is installed:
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
    "iterator",
    "mint_iterator",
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
    "values_list_fast": "dj-mint values_list()",
    "values_fast": "dj-mint values()",
    "rust_fetch_loop": "dj-mint list(qs)",
    "fast_iter_py": "hydrate only (python)",
    "fast_iter_rust": "hydrate only (rust)",
    "rust_hydrate_loop": "rust hydrate only",
    "from_db_loop": "from_db() loop",
    "fast_new_loop": "__new__+dict.update",
    "raw_cursor": "raw cursor",
    "djox_list": "djox list(qs)",
}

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
        reason = dj_mint.ineligible_reason(
            qs(), allow_select_related=bool(select_related), allow_annotations=True
        )
        if reason:
            print(f"note: dj_mint fast path not eligible for {model.__name__}: {reason}")
        else:

            fetch_mode = qs()._fetch_mode

            def rust_hydrate_loop():
                return dj_mint.hydrate_rows(model, rows, db, attnames, fetch_mode=fetch_mode)

            def mint_iterator():
                q = sliced(qs())
                q._iterable_class = dj_mint.MintModelIterable
                return list(q.iterator(chunk_size=2000))

            def mint_qs():
                # The LazyQuerySet chain install() would produce: order_by on a
                # pristine base records an op instead of building a Query.
                # mint_filter must be called by hand for the same reason:
                # without install()'s patch, .filter() on a LazyQuerySet is
                # stock QuerySet.filter and would realize the queryset.
                from dj_mint.lazy import mint_filter, mint_order_by

                q = mint_order_by(model._default_manager.using(db), "pk")
                if select_related:
                    q = q.select_related(*select_related)
                if filter_kwargs:
                    q = mint_filter(q, **filter_kwargs(n))
                if annotate_kwargs:
                    # annotate() isn't a lazy op: LazyQuerySet.__getattr__
                    # forwards to the realized queryset, matching how an
                    # installed chain behaves (stock annotate build).
                    q = q.annotate(**annotate_kwargs(n))
                return q

            def _with_execute_sql(fn):
                # install() patches SQLCompiler.execute_sql, which the
                # LazyQuerySet count/exists capture needs on a shape miss
                # (hits never reach it). Patch only for the call so the
                # stock variants above stay genuinely stock.
                from django.db.models.sql.compiler import SQLCompiler

                from dj_mint.compiler import _STOCK_EXECUTE_SQL, mint_execute_sql

                def run():
                    if SQLCompiler.execute_sql is mint_execute_sql:
                        return fn()
                    SQLCompiler.execute_sql = mint_execute_sql
                    try:
                        return fn()
                    finally:
                        SQLCompiler.execute_sql = _STOCK_EXECUTE_SQL

                return run

            def mint_count():
                return _with_execute_sql(lambda: mint_qs().count())()

            def mint_exists():
                return _with_execute_sql(lambda: mint_qs().exists())()

            def end_to_end(iterable_cls):
                def run():
                    q = sliced(qs())
                    q._iterable_class = iterable_cls
                    return list(q)

                return run

            if select_related:
                variants_extra = {
                    "mint_iterator": mint_iterator,
                    "mint_count": mint_count,
                    "mint_exists": mint_exists,
                    "fast_iter_rust": end_to_end(dj_mint.HydrateOnlyModelIterable),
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

                variants_extra = {
                    "mint_iterator": mint_iterator,
                    "mint_count": mint_count,
                    "mint_exists": mint_exists,
                    "values_list_fast": values_list_fast,
                    "values_fast": values_fast,
                    "rust_hydrate_loop": rust_hydrate_loop,
                    "fast_iter_py": end_to_end(dj_mint.HydrateOnlyPyModelIterable),
                    "fast_iter_rust": end_to_end(dj_mint.HydrateOnlyModelIterable),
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
            q = sliced(model._default_manager.using("djox").order_by("pk"))
            if select_related:
                q = q.select_related(*select_related)
            if filter_kwargs:
                q = q.filter(**filter_kwargs(n))
            if annotate_kwargs:
                q = q.annotate(**annotate_kwargs(n))
            return list(q)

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
        "rust_hydrate_loop",
        "fast_iter_py",
        "fast_iter_rust",
        "rust_fetch_loop",
        "mint_iterator",
    ):
        if name not in variants:
            continue
        got = variants[name]()
        assert len(got) == len(stock), f"{name}: {len(got)} rows vs {len(stock)}"
        drop = drop_attrs if name == "rust_hydrate_loop" else ()
        for a, b in zip(stock, got):
            _same_instance(a, b, name, set(), drop)
        checked.append(name)
    for name, stock_name in (("values_list_fast", "values_list"), ("values_fast", "values")):
        if name not in variants or stock_name not in variants:
            continue
        assert variants[name]() == variants[stock_name](), f"{name}: output differs"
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
        t0 = time.perf_counter()
        for _ in range(number):
            fn()
        if time.perf_counter() - t0 >= min_sample_s:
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
        for _ in range(warmup):
            fn()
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
            t0 = time.perf_counter()
            for _ in range(number):
                fn()
            dt = time.perf_counter() - t0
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


def paired_ratio(base, other):
    """How many times faster `other` is than `base`: the median of per-round
    ratios. time_interleaved() runs every variant once per round, so pairing
    samples from the same round cancels drift that affects both (database
    latency, CPU frequency, background load) instead of comparing medians
    taken at different moments."""
    return statistics.median(b / o for b, o in zip(base["samples_ms"], other["samples_ms"], strict=True))


def _ms(v):
    """Median render: 3 decimals below 1ms so adjacent ratios reconcile -
    paired_ratio compares per-round samples, not the rounded medians."""
    return f"{v:.3f}" if v < 1 else f"{v:.2f}"


def _row(label, r, base):
    ratio = f"{paired_ratio(base, r):.2f}x" if base else "-"
    return f"  {label:<24}{_ms(r['median_ms']):>10}{r['min_ms']:>9.2f}{r['us_per_row']:>9.2f}  {ratio:>10}"


def print_table(workload, res, verbose, verified):
    base = res.get(BASELINE)
    rows_n = next(iter(res.values()))["rows"]
    header = f"\n== {workload} ({rows_n} rows) =="
    if verified:
        header += "  [dj-mint output verified identical to stock]"
    if verbose:
        print(header)
        print(f"  {'variant':<24}{'median ms':>10}{'min ms':>9}{'us/row':>9}  {'vs list(qs)':>10}")
        for v in VARIANT_ORDER:
            if v in res:
                print(_row(LABELS[v] if v in LABELS else v, res[v], base))
        return
    print(header)
    has_djox = "djox_list" in res
    head = f"  {'approach':<20}{'django ms':>12}{'dj-mint ms':>12}{'dj-mint':>10}"
    if has_djox:
        head += f"{'djox ms':>12}{'djox':>10}"
    print(head)
    # (row label, django variant, dj-mint variant, djox variant)
    rows = [
        ("list(qs)", "list_qs", "rust_fetch_loop", "djox_list"),
        ("qs.iterator()", "iterator", "mint_iterator", None),
        ("values_list()", "values_list", "values_list_fast", None),
        ("values()", "values", "values_fast", None),
        ("qs.count()", "qs_count", "mint_count", None),
        ("qs.exists()", "qs_exists", "mint_exists", None),
    ]
    for label, dj, mint, djox in rows:
        if dj not in res:
            continue
        line = f"  {label:<20}{_ms(res[dj]['median_ms']):>12}"
        if mint in res:
            line += f"{_ms(res[mint]['median_ms']):>12}{paired_ratio(res[dj], res[mint]):>9.2f}x"
        else:
            line += f"{'-':>12}{'-':>10}"
        if has_djox:
            if djox in res:
                line += f"{_ms(res[djox]['median_ms']):>12}{paired_ratio(res[dj], res[djox]):>9.2f}x"
            else:
                line += f"{'-':>12}{'-':>10}"
        print(line)
    print("  (speedup = median of per-round ratios, so it won't exactly equal")
    print("   django ms / dj-mint ms; pairing cancels timing drift)")


def print_attribution(res, verbose):
    """Rough split of list_qs. Layers overlap in code, so treat as indicative."""
    need = ("raw_cursor", "values_list", "list_qs")
    if not all(k in res for k in need):
        return
    total = res["list_qs"]["median_ms"]
    db = res["raw_cursor"]["median_ms"]
    conv = max(res["values_list"]["median_ms"] - db, 0)
    hyd = max(total - res["values_list"]["median_ms"], 0)
    print(
        f"  where list(qs) time goes: driver+SQL {db / total:.0%}, "
        f"column converters {conv / total:.0%}, row->model {hyd / total:.0%}"
    )
    if not verbose:
        print("  (--verbose shows the per-layer ceiling loops)")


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
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rows", default="100,10000", help="comma-separated row counts to benchmark (default 100,10000)")
    p.add_argument("--repeats", type=int, default=15)
    p.add_argument("--warmup", type=int, default=3)
    p.add_argument(
        "--min-sample-ms",
        type=float,
        default=20,
        help="each sample times enough calls to last at least this long (default 20)",
    )
    p.add_argument("--no-gc", action="store_true", help="disable the GC while timing (isolates pure CPU cost)")
    p.add_argument("--settings", help="your Django settings module (use your own database)")
    p.add_argument("--model", help="app_label.Model to benchmark from your own database (needs --settings)")
    p.add_argument("--db-url", help="postgres://user:pw@host:port/db for the built-in models")
    p.add_argument("--djox", action="store_true", help="also run the workloads through djox (adds a 'djox' db alias)")
    p.add_argument("--json", help="write results to this file")
    p.add_argument("--label", default="", help="free-text label stored in the JSON (e.g. 'patched')")
    p.add_argument("--profile", help="workload/variant to cProfile, e.g. wide/list_qs")
    p.add_argument("--verbose", action="store_true", help="show all diagnostic variants in one table")
    p.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    p.add_argument("--threshold", type=float, default=0.10, help="minimum relative change to call real in --compare")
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

    results = {}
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
                verified = bool(
                    check_fast_variants(model, variants, set(akw(n)) if akw else ())
                )
                qc = check_query_count(variants, "default")
                if qc != 1:
                    print(f"note: {wname} list_qs ran {qc} queries (expected 1); results include that cost")

                names = [v for v in VARIANT_ORDER if v in variants]
                for vname in names:
                    if args.profile == f"{wname}/{vname}":
                        pr = cProfile.Profile()
                        pr.enable()
                        for _ in range(max(args.repeats // 3, 3)):
                            variants[vname]()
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
                print_table(name, res, args.verbose, verified)
                print_attribution(res, args.verbose)
    finally:
        if built:
            teardown(connection, *built)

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
