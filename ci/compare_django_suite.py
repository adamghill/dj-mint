"""Compare two runtests.py logs: fast failures must be a subset of
baseline failures + the allowlist.

Usage: compare_django_suite.py BASELINE_LOG MINT_LOG ALLOWLIST
Exit 0 = clean; 1 = fast has failures stock doesn't.
"""

import re
import sys

LINE = re.compile(r"^(?:FAIL|ERROR): \S+ \((\S+)\)", re.MULTILINE)


def failures(path):
    try:
        with open(path, errors="replace") as f:
            return set(LINE.findall(f.read()))
    except FileNotFoundError:
        return None


baseline = failures(sys.argv[1])
fast = failures(sys.argv[2])
allow = set()
try:
    with open(sys.argv[3]) as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith("#"):
                allow.add(line)
except FileNotFoundError:
    pass

if fast is None:
    print("no fast log found")
    sys.exit(1)
if baseline is None:
    print("no baseline log found (skipped on all-green runs)")
    baseline = set()

new = sorted(fast - baseline - allow)
print(f"fast failures: {len(fast)}, baseline failures: {len(baseline)}, allowed: {len(allow)}")
if fast:
    print(
        "fast-only failures not in baseline/allowlist:"
        if new
        else "fast failures all in baseline/allowlist"
    )
for name in new:
    print(f"  {name}")
sys.exit(1 if new else 0)
