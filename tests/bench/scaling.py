#!/usr/bin/env python3
"""Fixed cost per query vs cost per row, stock Django vs dj_mint.

A single "list(Book.objects.all())" timing mixes two different things: the work every query
pays once (build the Query, compile SQL, run it, set up hydration) and the work every row pays
(convert cells, build the instance). dj_mint attacks both, with different mechanisms (the shape
cache and lazy querysets for the first, the Rust loop for the second), and they regress
independently. So time each workload at several row counts and fit

    t(n) = a + b * n          a = fixed us/query,  b = us/row

per implementation. Fitting uses relative-error weights (1/t^2) so the small sizes - where the
intercept lives - are not drowned out by the 10k-row point.

    python tests/bench/scaling.py                        # table, SQLite in memory
    python tests/bench/scaling.py --json base.json       # save
    python tests/bench/scaling.py --compare base.json    # exit 1 if mint's a or b regressed
    python tests/bench/scaling.py --quick                # small sizes, few repeats (smoke)
    DJ_MINT_TEST_DB=postgres:benchdb python tests/bench/scaling.py

Wall-clock numbers are noisy on shared machines; --compare is for a quiet machine. For a
hardware-independent gate see test_calls.py (Python call counts) and instructions.py.
"""

import argparse
import gc
import itertools
import json
import platform
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ -> `testapp`

from testapp.settings import configure  # noqa: E402

configure(["testapp"])  # NOT dj_mint: install()/uninstall() are toggled per measurement

import django  # noqa: E402
from django.db import connection, transaction  # noqa: E402
from django.db.models import F, OuterRef, Subquery, Sum  # noqa: E402

import dj_mint  # noqa: E402
from testapp.models import Author, Book, Tag  # noqa: E402

SIZES = (1, 10, 100, 1000, 10000)
QUICK_SIZES = (1, 10, 100, 1000)


def sized_workloads():
    """name -> make(n) returning a zero-arg callable that reads n rows."""

    def limit(qs, n):
        return qs.order_by("pk")[:n]

    return {
        "list": lambda n: lambda: list(limit(Book.objects.all(), n)),
        "select_related": lambda n: lambda: list(limit(Book.objects.select_related("author"), n)),
        "values": lambda n: lambda: list(limit(Book.objects.all(), n).values("id", "title", "doc")),
        "values_list": lambda n: (
            lambda: list(limit(Book.objects.all(), n).values_list("id", "title"))
        ),
        "iterator": lambda n: lambda: list(limit(Book.objects.all(), n).iterator(chunk_size=2000)),
        "only": lambda n: lambda: list(limit(Book.objects.only("id", "title"), n)),
    }


def fixed_workloads():
    """One-row-ish queries: all fixed cost. name -> zero-arg callable."""
    pk = Book.objects.order_by("pk").values_list("pk", flat=True)[0]
    return {
        "get_pk": lambda: Book.objects.get(pk=pk),
        "filter_first": lambda: Book.objects.filter(pages=3).first(),
        "filter_list_small": lambda: list(Book.objects.filter(pages__lt=3)),
        "count": lambda: Book.objects.filter(pages__lt=500).count(),
        "exists": lambda: Book.objects.filter(pages=3).exists(),
        "join_filter": lambda: list(Book.objects.filter(author__name="a1", pages__lt=40)[:3]),
    }


def regression_workloads():
    """Forms that must never be slower than stock, timed wall-clock (the frame gate in
    test_forms.py cannot see every cost), plus fixed workloads whose literal changes on every
    call: real traffic rarely repeats a value, so the value-keyed memos miss. name -> callable."""
    pks = list(Book.objects.order_by("pk").values_list("pk", flat=True)[:500])
    obj = Book.objects.order_by("pk").first()
    author = Author.objects.order_by("pk").first()
    nxt = itertools.cycle(range(len(pks))).__next__

    def update():
        with transaction.atomic():
            Book.objects.filter(pk=obj.pk).update(pages=F("pages"))

    return {
        "get_pk_varying": lambda: Book.objects.get(pk=pks[nxt()]),
        "filter_first_varying": lambda: Book.objects.filter(pages=nxt()).first(),
        "save": obj.save,
        "update": update,
        "annotated_exists": lambda: (
            Book.objects.order_by("pk").annotate(s=Sum("pages")).filter(pages__lt=3).exists()
        ),
        "related_manager": lambda: list(author.books.all()[:3]),
        "union": lambda: list(Book.objects.filter(pages=1).union(Book.objects.filter(pages=2))),
        "subquery": lambda: list(
            Author.objects.annotate(
                m=Subquery(Book.objects.filter(author=OuterRef("pk")).values("pages")[:1])
            )[:3]
        ),
    }


# --- timing -----------------------------------------------------------------------------------


def measure(fn, min_time=0.05, rounds=5):
    """Seconds per call: best of `rounds` batch means (the minimum is the least noisy estimator
    of the cost of the code itself; everything else is interference)."""
    fn()
    fn()
    t0 = time.perf_counter()
    fn()
    est = max(time.perf_counter() - t0, 1e-7)
    loops = max(1, int(min_time / est))
    best = float("inf")
    for _ in range(rounds):
        t0 = time.perf_counter()
        for _ in range(loops):
            fn()
        best = min(best, (time.perf_counter() - t0) / loops)
    return best


def fit(points):
    """Weighted least squares of t = a + b*n over {n: seconds}, weights 1/t^2 (relative error).

    Returns (a, b, r2): a in seconds/query, b in seconds/row; r2 is the weighted R^2."""
    ns = sorted(points)
    ts = [points[n] for n in ns]
    ws = [1.0 / (t * t) for t in ts]
    sw = sum(ws)
    swx = sum(w * n for w, n in zip(ws, ns, strict=True))
    swy = sum(w * t for w, t in zip(ws, ts, strict=True))
    swxx = sum(w * n * n for w, n in zip(ws, ns, strict=True))
    swxy = sum(w * n * t for w, n, t in zip(ws, ns, ts, strict=True))
    denom = sw * swxx - swx * swx
    b = (sw * swxy - swx * swy) / denom if denom else 0.0
    a = (swy - b * swx) / sw
    mean = swy / sw
    ss_tot = sum(w * (t - mean) ** 2 for w, t in zip(ws, ts, strict=True))
    ss_res = sum(w * (t - (a + b * n)) ** 2 for w, n, t in zip(ws, ns, ts, strict=True))
    return a, b, (1.0 - ss_res / ss_tot) if ss_tot else 1.0


def timed(which, fn, min_time, rounds):
    """measure(fn) with stock or dj_mint active (and the collector off, so it can't fire inside
    one implementation's timing but not the other's)."""
    (dj_mint.install if which == "mint" else dj_mint.uninstall)()
    try:
        gc.collect()
        gc.disable()
        try:
            return measure(fn, min_time, rounds)
        finally:
            gc.enable()
    finally:
        dj_mint.uninstall()


def collect(sizes, min_time, rounds):
    """Interleave stock and mint per point so drift (thermal, other processes) hits both."""
    results = {"sized": {}, "fixed": {}, "regressions": {}}
    for name, make in sized_workloads().items():
        pts = {"stock": {}, "mint": {}}
        for n in sizes:
            fn = make(n)
            for which in ("stock", "mint"):
                pts[which][n] = timed(which, fn, min_time, rounds)
        entry = {}
        for which in ("stock", "mint"):
            a, b, r2 = fit(pts[which])
            entry[which] = {
                "a_us": a * 1e6,
                "b_us": b * 1e6,
                "r2": r2,
                "points_us": {str(n): t * 1e6 for n, t in pts[which].items()},
            }
        results["sized"][name] = entry
    for name, fn in fixed_workloads().items():
        results["fixed"][name] = {
            which: {"us": timed(which, fn, min_time, rounds) * 1e6} for which in ("stock", "mint")
        }
    for name, fn in regression_workloads().items():
        results["regressions"][name] = {
            which: {"us": timed(which, fn, min_time, rounds) * 1e6} for which in ("stock", "mint")
        }
    return results


# --- reporting --------------------------------------------------------------------------------


def break_even(entry):
    """Row count above which mint wins, if its fixed cost is higher than stock's (else None)."""
    da = entry["mint"]["a_us"] - entry["stock"]["a_us"]
    db = entry["stock"]["b_us"] - entry["mint"]["b_us"]
    if da <= 0 or db <= 0:
        return None
    return da / db


def render(results):
    out = ["", "Per-query (fixed) cost a and per-row cost b, fit of t(n) = a + b*n", ""]
    out.append(
        f"{'workload':<18}{'a stock':>10}{'a mint':>10}{'a x':>7}   {'b stock':>10}{'b mint':>10}{'b x':>7}   {'r2 s/m':>11}"
    )
    out.append(
        f"{'':<18}{'us/query':>10}{'us/query':>10}{'':>7}   {'us/row':>10}{'us/row':>10}{'':>7}"
    )
    for name, e in results["sized"].items():
        s, m = e["stock"], e["mint"]
        ax = s["a_us"] / m["a_us"] if m["a_us"] > 0 else float("inf")
        bx = s["b_us"] / m["b_us"] if m["b_us"] > 0 else float("inf")
        be = break_even(e)
        note = f"   mint wins above ~{be:.0f} rows" if be else ""
        out.append(
            f"{name:<18}{s['a_us']:>10.1f}{m['a_us']:>10.1f}{ax:>6.2f}x   {s['b_us']:>10.3f}{m['b_us']:>10.3f}{bx:>6.2f}x   {s['r2']:>5.3f}/{m['r2']:<5.3f}{note}"
        )
    out += ["", f"{'fixed-cost query':<18}{'stock us':>10}{'mint us':>10}{'speedup':>9}"]
    for name, e in results["fixed"].items():
        s, m = e["stock"]["us"], e["mint"]["us"]
        out.append(f"{name:<18}{s:>10.1f}{m:>10.1f}{s / m:>8.2f}x")
    if results.get("regressions"):
        out += ["", f"{'must beat stock':<22}{'stock us':>10}{'mint us':>10}{'speedup':>9}"]
        for name, e in results["regressions"].items():
            s, m = e["stock"]["us"], e["mint"]["us"]
            flag = "   <-- slower than stock" if m > s else ""
            out.append(f"{name:<22}{s:>10.1f}{m:>10.1f}{s / m:>8.2f}x{flag}")
    out.append("")
    out.append("x columns: stock/mint (higher is better for mint). a = per-query, b = per-row.")
    return "\n".join(out)


def compare(old, new, tolerance):
    """Regressions of mint's own a / b / fixed costs vs a saved run. Returns [message, ...]."""
    bad = []
    for name, e in new["sized"].items():
        o = old["sized"].get(name)
        if not o:
            continue
        for key, label in (("a_us", "per-query"), ("b_us", "per-row")):
            before, after = o["mint"][key], e["mint"][key]
            if before > 0 and after > before * (1 + tolerance):
                bad.append(
                    f"{name}: mint {label} {before:.3f} -> {after:.3f} us ({after / before - 1:+.0%})"
                )
    for section in ("fixed", "regressions"):
        for name, e in new.get(section, {}).items():
            o = old.get(section, {}).get(name)
            if o and e["mint"]["us"] > o["mint"]["us"] * (1 + tolerance):
                bad.append(f"{name}: mint {o['mint']['us']:.1f} -> {e['mint']['us']:.1f} us")
    return bad


# --- data + main ------------------------------------------------------------------------------


def ensure_data(rows):
    """Create the tables if the caller (a script run) hasn't, and top Book up to `rows`."""
    created = False
    if Book._meta.db_table not in connection.introspection.table_names():
        with connection.schema_editor() as ed:
            for m in (Tag, Author, Book):  # Author's M2M through table references Tag
                ed.create_model(m)
        created = True
    if not Author.objects.exists():
        Author.objects.bulk_create([Author(name=f"a{i}", city="nyc") for i in range(10)])
    have = Book.objects.count()
    if have < rows:
        authors = list(Author.objects.all())
        Book.objects.bulk_create(
            Book(
                title=f"t{i}",
                pages=i,
                doc={"z": i, "a": [1.5, None]},
                flag=i % 2 == 0,
                author=authors[i % len(authors)],
            )
            for i in range(have, rows)
        )
    return created


def drop_data():
    with connection.schema_editor() as ed:
        for m in (Book, Author, Tag):
            ed.delete_model(m)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--quick", action="store_true", help="sizes up to 1000, fewer repeats")
    ap.add_argument(
        "--sizes", type=lambda s: tuple(int(x) for x in s.split(",")), help="e.g. 1,10,100,1000"
    )
    ap.add_argument(
        "--min-time", type=float, help="seconds per timing batch (default 0.05; --quick 0.01)"
    )
    ap.add_argument(
        "--rounds", type=int, help="batches per point, best is kept (default 5; --quick 3)"
    )
    ap.add_argument("--json", help="write results here")
    ap.add_argument("--compare", help="saved --json; exit 1 if mint's a/b/fixed cost regressed")
    ap.add_argument(
        "--tolerance", type=float, default=0.15, help="allowed regression (default 0.15)"
    )
    args = ap.parse_args(argv)

    sizes = args.sizes or (QUICK_SIZES if args.quick else SIZES)
    min_time = args.min_time or (0.01 if args.quick else 0.05)
    rounds = args.rounds or (3 if args.quick else 5)
    created = ensure_data(max(sizes))
    try:
        results = collect(sizes, min_time, rounds)
    finally:
        if created:
            drop_data()
    results["meta"] = {
        "python": platform.python_version(),
        "django": django.get_version(),
        "db": connection.vendor,
        "sizes": list(sizes),
        "platform": platform.platform(),
    }
    print(render(results))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2))
    if args.compare:
        bad = compare(json.loads(Path(args.compare).read_text()), results, args.tolerance)
        if bad:
            print("REGRESSIONS vs", args.compare)
            print("\n".join("  " + b for b in bad))
            return 1
        print("no regressions vs", args.compare)
    return 0


if __name__ == "__main__":
    sys.exit(main())
