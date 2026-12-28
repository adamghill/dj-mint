#!/usr/bin/env python3
"""dj_mint next to the ways of avoiding N+1 loads: django-auto-prefetch and fetch modes.

They solve different problems. django-auto-prefetch and FETCH_PEERS (Django 6.1) run fewer
queries; dj_mint makes each query and each row cheaper. So each one is timed with dj_mint off and
on, over the same tables:

    default          plain models: reading a foreign key in a loop is a query per row
    prefetch_related the same models, with the relation named by hand (foreign key read only)
    auto-prefetch    models, manager and foreign key from django-auto-prefetch
    fetch peers      plain models whose manager returns .fetch_mode(FETCH_PEERS) (Django 6.1+)

    python tests/bench/fetching.py                 # SQLite in memory, 10 and 1000 rows
    python tests/bench/fetching.py --rows 100      # other row counts, comma separated
    python tests/bench/fetching.py --quick         # few repeats (smoke)
    DJ_MINT_TEST_DB=postgres:benchdb python tests/bench/fetching.py

Every book has its own author, so the second query is as large as the first.
Rows and SQL are checked, dj_mint against stock, before anything is timed.
"""

import argparse
import json
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ -> `testapp`

from testapp.settings import configure, drop_leftover_tables

configure(["testapp"])  # NOT dj_mint: install()/uninstall() are toggled per measurement

import auto_prefetch
import django
import scaling
from django.db import connection, models
from django.test.utils import CaptureQueriesContext

import dj_mint
from testapp.models import Author, Book, Tag

try:
    from django.db.models import FETCH_PEERS
except ImportError:  # Django < 6.1
    FETCH_PEERS = None

# The models below read the testapp tables, so every variant gets the same rows.


class AutoAuthor(auto_prefetch.Model):
    name = models.CharField(max_length=20)
    city = models.CharField(max_length=20, null=True)

    class Meta(auto_prefetch.Model.Meta):
        app_label = "testapp"
        db_table = Author._meta.db_table
        managed = False


class AutoBook(auto_prefetch.Model):
    title = models.CharField(max_length=50)
    pages = models.IntegerField()
    doc = models.JSONField(null=True)
    flag = models.BooleanField(default=True)
    author = auto_prefetch.ForeignKey(AutoAuthor, models.CASCADE, null=True)

    class Meta(auto_prefetch.Model.Meta):
        app_label = "testapp"
        db_table = Book._meta.db_table
        managed = False


class PeersManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().fetch_mode(FETCH_PEERS)


class PeersBook(models.Model):
    title = models.CharField(max_length=50)
    pages = models.IntegerField()
    doc = models.JSONField(null=True)
    flag = models.BooleanField(default=True)
    author = models.ForeignKey(Author, models.CASCADE, null=True, related_name="+")

    objects = PeersManager()

    class Meta:
        app_label = "testapp"
        db_table = Book._meta.db_table
        managed = False


def variants():
    """name -> the Book model to query."""
    found = {"default": Book, "auto-prefetch": AutoBook}
    if FETCH_PEERS is not None:
        found["fetch peers"] = PeersBook
    return found


def workloads(rows):
    """workload -> {variant: zero-arg callable}."""
    pk = Book.objects.order_by("pk").values_list("pk", flat=True)[0]

    def first(qs, n):
        return qs.order_by("pk")[:n]

    def read_author(qs):
        return [book.author.name for book in qs]

    out = {"get()": {v: lambda m=m: [m.objects.get(pk=pk)] for v, m in variants().items()}}
    for n in rows:
        out[f"list, {n} rows"] = {
            v: lambda m=m, n=n: list(first(m.objects.all(), n)) for v, m in variants().items()
        }
        reads = {
            v: lambda m=m, n=n: read_author(first(m.objects.all(), n))
            for v, m in variants().items()
        }
        reads["prefetch_related"] = lambda n=n: read_author(
            first(Book.objects.prefetch_related("author"), n)
        )
        out[f"read foreign key, {n} rows"] = reads
        out[f"select_related, {n} rows"] = {
            v: lambda m=m, n=n: read_author(first(m.objects.select_related("author"), n))
            for v, m in variants().items()
        }
    return out


def observe(which, fn):
    """(rows, SQL) of the third run: dj_mint serves a query shape from its cache from then on."""
    (dj_mint.install if which == "mint" else dj_mint.uninstall)()
    try:
        fn()
        fn()
        with CaptureQueriesContext(connection) as queries:
            result = fn()
        rows = [
            tuple(getattr(row, f.attname) for f in row._meta.concrete_fields)
            if isinstance(row, models.Model)
            else row
            for row in result
        ]
        return rows, [q["sql"] for q in queries.captured_queries]
    finally:
        dj_mint.uninstall()


def check(workload, fns):
    """Raise unless every variant returns the same rows, and dj_mint runs stock's SQL.
    Returns {variant: number of queries}."""
    expected, counts = None, {}
    for variant, fn in fns.items():
        stock, mint = observe("stock", fn), observe("mint", fn)
        if stock != mint:
            raise AssertionError(f"{workload}, {variant}: dj_mint's rows or SQL differ from stock")
        expected = stock[0] if expected is None else expected
        if not expected or stock[0] != expected:
            raise AssertionError(f"{workload}, {variant}: no rows, or not the other variants' rows")
        counts[variant] = len(stock[1])
    return counts


def collect(rows, min_time, passes):
    """workload -> {variant: {"queries", "stock_us", "mint_us"}}.

    Every pass times each variant with stock and with dj_mint once, and the best pass counts: a
    burst of load then slows one pass of everything, not every timing of one variant."""
    results = {}
    for workload, fns in workloads(rows).items():
        counts = check(workload, fns)
        best = {(variant, which): float("inf") for variant in fns for which in ("stock", "mint")}
        for _ in range(passes):
            for variant, which in best:
                seconds = scaling.timed(which, fns[variant], min_time, rounds=1)
                best[variant, which] = min(best[variant, which], seconds)
        results[workload] = {
            variant: {
                "queries": counts[variant],
                "stock_us": best[variant, "stock"] * 1e6,
                "mint_us": best[variant, "mint"] * 1e6,
            }
            for variant in fns
        }
    return results


def render(results):
    out = []
    for workload, entries in results.items():
        out += ["", f"{workload:<34}{'queries':>8}{'stock us':>11}{'mint us':>11}{'speedup':>9}"]
        for variant, e in entries.items():
            ratio = e["stock_us"] / e["mint_us"]
            out.append(
                f"  {variant:<32}{e['queries']:>8}{e['stock_us']:>11.1f}{e['mint_us']:>11.1f}{ratio:>8.2f}x"
            )
    out += ["", "speedup: stock/mint for that line (higher is better for mint)."]
    if FETCH_PEERS is None:
        out.append("fetch peers needs Django 6.1.")
    return "\n".join(out)


def create_data(rows):
    drop_leftover_tables(connection)
    with connection.schema_editor() as ed:
        for m in (Tag, Author, Book):  # Author's M2M through table references Tag
            ed.create_model(m)
    add_data(rows)


def add_data(rows):
    authors = Author.objects.bulk_create(Author(name=f"a{i}", city="nyc") for i in range(rows))
    Book.objects.bulk_create(
        Book(title=f"t{i}", pages=i, doc={"z": i, "a": [1.5, None]}, author=author)
        for i, author in enumerate(authors)
    )


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--rows", type=lambda s: tuple(int(x) for x in s.split(",")), default=(10, 1000)
    )
    ap.add_argument("--quick", action="store_true", help="fewer repeats")
    ap.add_argument("--json", help="write results here")
    args = ap.parse_args(argv)

    create_data(max(args.rows))
    try:
        results = collect(args.rows, *((0.01, 3) if args.quick else (0.02, 25)))
    finally:
        scaling.drop_data()
    versions = f"Python {platform.python_version()}, Django {django.get_version()}"
    print(f"{versions}, {connection.vendor}")
    print(render(results))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
