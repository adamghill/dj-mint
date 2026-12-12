#!/usr/bin/env python3
"""CPU instruction counts per query under callgrind: a timing-free regression gate for CI.

Shared CI runners make wall-clock gates useless below ~20%. Instructions executed are almost
noise-free (same binary, same inputs -> same count, to well under 1%), so they can gate a 2%
regression. Linux only (needs valgrind). Counts depend on the machine's libc/Python build, so
the gate compares the *ratio* mint/stock measured in the same job - both sides share every
environmental difference - not absolute numbers.

Startup (importing Django, creating tables) costs far more than one query, so each workload runs
in two child processes that differ only in repetitions; the difference divided by the extra
repetitions is the steady-state cost of one call:

    per_call = (IR(rounds=R2) - IR(rounds=R1)) / (R2 - R1)

    python tests/bench/instructions.py                      # table
    python tests/bench/instructions.py --json now.json
    python tests/bench/instructions.py --compare base.json  # exit 1 if a mint/stock ratio rose >2%

The Python-call counters in test_calls.py cover the same ground without valgrind (and run
everywhere); this adds the Rust side, which call counts cannot see.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
R1, R2 = 50, 450  # a wide gap: the delta must dominate run-to-run noise
# (workload, rows) - rows is ignored for the fixed-cost workloads
WORKLOADS = [
    ("list", 100),
    ("select_related", 100),
    ("values_list", 100),
    ("get_pk", 0),
    ("filter_first", 0),
    ("count", 0),
]
COLLECTED = re.compile(r"Collected\s*:\s*(\d+)")


def parse_collected(stderr):
    """The instruction total from callgrind's end-of-run summary ('==123== Collected : 4567')."""
    found = COLLECTED.findall(stderr)
    if not found:
        raise ValueError("no 'Collected :' line in valgrind output:\n" + stderr[-800:])
    return int(found[-1])


def per_call(ir_small, ir_large, rounds_small=R1, rounds_large=R2):
    return (ir_large - ir_small) / (rounds_large - rounds_small)


def reliable(ir_small, ir_small_again, ir_large, factor=5):
    """Is the (large - small) delta clearly above the noise between two identical runs?

    Two runs of the same command differ slightly (allocator, GC timing, hash-dependent
    layouts); startup is ~1e9 instructions, so a ~1% wobble is ~1e7 - bigger than one query's
    worth of work. A delta under `factor` x that wobble is not a measurement."""
    noise = abs(ir_small - ir_small_again)
    return (ir_large - ir_small) > factor * max(noise, 1)


def compare(old, new, tolerance):
    """Workloads whose mint/stock instruction ratio rose by more than `tolerance`."""
    bad = []
    for name, entry in new["workloads"].items():
        before = old["workloads"].get(name)
        if before and not (entry.get("reliable", True) and before.get("reliable", True)):
            continue  # a noisy measurement can neither prove nor disprove a regression
        if before and entry["ratio"] > before["ratio"] * (1 + tolerance):
            bad.append(f"{name}: mint/stock {before['ratio']:.3f} -> {entry['ratio']:.3f}")
    return bad


def run_child(impl, workload, rows, rounds):
    if shutil.which("valgrind") is None:
        raise SystemExit("valgrind not found (Linux only: apt install valgrind)")
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [
            "valgrind",
            "--tool=callgrind",
            f"--callgrind-out-file={tmp}/cg.out",
            sys.executable,
            str(HERE),
            "--child",
            impl,
            workload,
            str(rows),
            str(rounds),
        ]
        env = {**os.environ, "PYTHONHASHSEED": "0", "PYTHONMALLOC": "malloc"}
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    if proc.returncode:
        raise SystemExit(f"child failed ({impl} {workload}):\n{proc.stderr[-1500:]}")
    return parse_collected(proc.stderr)


def child(impl, workload, rows, rounds):
    """Runs inside valgrind: set up, warm, run the workload `rounds` times."""
    sys.path.insert(0, str(HERE.parent))
    import scaling  # configures Django, imports dj_mint and the models

    import dj_mint

    scaling.ensure_data(max(rows, 100))
    sized, fixed = scaling.sized_workloads(), scaling.fixed_workloads()
    fn = sized[workload](rows) if workload in sized else fixed[workload]
    (dj_mint.install if impl == "mint" else dj_mint.uninstall)()
    for _ in range(3):
        fn()
    for _ in range(rounds):
        fn()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--child"]:
        _, impl, workload, rows, rounds = argv
        child(impl, workload, int(rows), int(rounds))
        return 0
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--json")
    ap.add_argument("--compare")
    ap.add_argument("--tolerance", type=float, default=0.02)
    args = ap.parse_args(argv)

    results = {"workloads": {}}
    print(f"{'workload':<18}{'stock Minstr':>14}{'mint Minstr':>13}{'mint/stock':>12}")
    for name, rows in WORKLOADS:
        calls, ok = {}, True
        for impl in ("stock", "mint"):
            small, again, large = (run_child(impl, name, rows, r) for r in (R1, R1, R2))
            calls[impl] = per_call(small, large)
            ok = ok and reliable(small, again, large)
        ratio = calls["mint"] / calls["stock"]
        results["workloads"][name] = {
            "stock": calls["stock"],
            "mint": calls["mint"],
            "ratio": ratio,
            "rows": rows,
            "reliable": ok,
        }
        flag = "" if ok else "   (noisy: delta not clearly above run-to-run noise; not comparable)"
        print(
            f"{name:<18}{calls['stock'] / 1e6:>14.3f}{calls['mint'] / 1e6:>13.3f}{ratio:>12.3f}{flag}"
        )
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
