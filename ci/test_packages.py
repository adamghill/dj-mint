"""Run third-party packages' own test suites on stock Django, then with dj_mint on.

    just test-packages                      # all of them
    just test-packages cte safedelete       # some
    just test-packages --django 5.2 mptt    # another Django series (default 6.1)

These packages bring their own QuerySet, Query, compiler or iterable classes, which Django's own
suite can't cover. A test that fails only with dj_mint is a bug, unless ALLOWED says why not.
Each package is cloned at its pinned tag into .cache/packages/, with a venv per Django series.
DJ_MINT_PATH=other/checkout/python tests another copy of dj_mint.
"""

import argparse
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache" / "packages"
HOOK = ROOT / "ci" / "packages_hook"
MINT = os.environ.get("DJ_MINT_PATH") or str(ROOT / "python")
# `-o addopts=` drops the package's coverage flags and early exits.
PYTEST = "python -m pytest -q -p no:cacheprovider -p no:randomly -o addopts= "


class Package(NamedTuple):
    repo: str
    tag: str
    requires: str
    command: str
    env: dict = {}


PACKAGES = {
    "auto-prefetch": Package(
        "tolomea/django-auto-prefetch",
        "1.14.0",
        "pytest pytest-django",
        PYTEST + "--ds=tests.settings tests",
        {"PYTHONPATH": "."},
    ),
    "cte": Package("dimagi/django-cte", "v5.0.1", "pytest pytest-unmagic", PYTEST),
    "guardian": Package(
        "django-guardian/django-guardian", "3.5.4", "pytest pytest-django django-environ", PYTEST
    ),
    "model-utils": Package(
        "jazzband/django-model-utils",
        "5.0.0",
        "pytest pytest-django time-machine freezegun",
        PYTEST,
        {"SQLITE": "1", "PYTHONPATH": "."},
    ),
    "modeltranslation": Package(
        "deschler/django-modeltranslation",
        "v0.20.6",
        "pytest pytest-django parameterized pillow django-stubs-ext",
        PYTEST,
        {"PYTHONPATH": "."},
    ),
    "mptt": Package(
        "django-mptt/django-mptt",
        "0.25",
        "mock-django model_bakery",
        "python tests/manage.py test myapp --exclude-tag=e2e",
    ),
    "parler": Package(
        "django-parler/django-parler", "v2.4", "django-polymorphic", "python runtests.py"
    ),
    "polymorphic": Package(
        "jazzband/django-polymorphic",
        "v4.11.7",
        "pytest pytest-django pytest-mock pytest-playwright django-test-migrations",
        PYTEST + "-m 'not integration'",
    ),
    "safedelete": Package(
        "makinacorpus/django-safedelete", "1.5.0", "packaging", "python runtests.py"
    ),
    "simple-history": Package(
        "django-commons/django-simple-history", "3.13.0", "", "python runtests.py"
    ),
    "taggit": Package(
        "jazzband/django-taggit",
        "7.0.0",
        "djangorestframework unidecode",
        "python -m django test --settings=tests.settings",
        {"PYTHONPATH": "."},
    ),
    "tree-queries": Package(
        "feincms/django-tree-queries",
        "0.33",
        "pytest pytest-django django-js-asset>=4",
        PYTEST + "--ds=testapp.settings tests",
        {"PYTHONPATH": "tests", "DB_BACKEND": "sqlite3", "DB_NAME": ":memory:"},
    ),
    "treebeard": Package(
        "django-treebeard/django-treebeard",
        "7.0.3",
        "pytest<9.1 pytest-django pytest-pythonpath pytest-benchmark<6 pytest-retry<1.8",
        PYTEST + "--no-migrations",
        {"DATABASE_ENGINE": "sqlite"},
    ),
    "wagtail": Package(
        "wagtail/wagtail",
        "v8.1.1",
        "Jinja2 boto3 freezegun azure-identity azure-mgmt-cdn>=12,<15 azure-mgmt-frontdoor>=1,<3 "
        "azure-mgmt-subscription>=2,<4 django-pattern-library responses factory-boy tblib polib",
        "python runtests.py --parallel 4",
    ),
}

# Tests that fail only with dj_mint, and why that is not a bug.
ALLOWED = {
    "mptt": {
        "test_custom_querysets (myapp.tests.ManagerTests.test_custom_querysets)": (
            "compares type(qs) of a filtered and an unfiltered queryset (ADR 0023)"
        ),
    },
}

# unittest: "FAIL: test_x (path.Class.test_x)". pytest: "FAILED tests/test_x.py::test_x - why".
FAILED = re.compile(
    r"^(?:(?:FAIL|ERROR): (\w+ \([\w.]+\))|(?:FAILED|ERROR|SUBFAILED\S*) (\S+\.py\S*))",
    re.MULTILINE,
)
RAN = re.compile(r"^Ran (\d+) tests?", re.MULTILINE)
PYTEST_TOTAL = re.compile(r"^(?=.* in [\d.]+s)=* ?((?:\d+ \w+(?:, )?)+)", re.MULTILINE)


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, check=False, **kwargs)


def tests_run(output):
    if ran := RAN.findall(output):
        return sum(map(int, ran))
    total = PYTEST_TOTAL.findall(output)
    return (
        sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed|xfailed)", total[-1]))
        if total
        else 0
    )


def prepare(name, series):
    """Clone and install the package; return (its folder, its venv)."""
    package = PACKAGES[name]
    source, venv = CACHE / f"{name}-{package.tag}", CACHE / f"venv-{series}-{name}-{package.tag}"
    steps = []
    if not source.exists():
        url = f"https://github.com/{package.repo}"
        steps.append(["git", "clone", "-q", "--depth", "1", "--branch", package.tag, url, source])
    if not (venv / "installed").exists():
        steps += [
            ["uv", "venv", "-q", "--clear", "--python", sys.executable, venv],
            ["uv", "pip", "install", "-q", "--python", venv / "bin/python", f"django~={series}.0"]
            + ["setuptools", "-e", source, *package.requires.split()],
        ]
    for step in steps:
        done = run(step)
        if done.returncode:
            raise RuntimeError(f"{' '.join(map(str, step))}\n{done.stderr[-2000:]}")
    (venv / "installed").touch()
    return source, venv


def suite(name, series, source, venv, mint):
    """Run the package's tests; return (tests run, failed tests, log file)."""
    package = PACKAGES[name]
    log = CACHE / f"{name}-{series}-{'mint' if mint else 'stock'}.log"
    used = log.with_suffix(".used")
    used.unlink(missing_ok=True)
    paths = [str(HOOK), *(str(source / p) for p in [package.env.get("PYTHONPATH")] if p)]
    env = {
        **os.environ,
        **package.env,
        "PATH": f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": os.pathsep.join(paths),
        "DJ_MINT_PATH": MINT if mint else "",
        "DJ_MINT_USED": str(used),
    }
    done = run(package.command, shell=True, cwd=source, env=env)
    output = done.stdout + done.stderr
    log.write_text(output)
    if mint and not used.exists():
        raise RuntimeError(f"dj_mint was never used, so this run proves nothing: see {log}")
    return tests_run(output), {a or b for a, b in FAILED.findall(output)}, log


def check(name, series):
    """(passed, one line about it)"""
    try:
        where = prepare(name, series)
        stock_ran, stock_failed, log = suite(name, series, *where, mint=False)
        if not stock_ran:
            return False, f"{name}: no tests ran on stock Django: see {log}"
        ran, failed, log = suite(name, series, *where, mint=True)
    except RuntimeError as e:
        return False, f"{name}: {e}"
    allowed = ALLOWED.get(name, {})
    new = sorted(failed - stock_failed - set(allowed))
    line = f"{name}: {ran} tests, {len(stock_failed)} fail on stock too"
    if skipped := failed & set(allowed) - stock_failed:
        line += f", {len(skipped)} allowed"
    if new or ran != stock_ran:
        lines = [f"{line}; {len(new)} fail only with dj_mint ({stock_ran} ran on stock): see {log}"]
        return False, "\n    ".join(lines + new)
    return True, line


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("packages", nargs="*", metavar="package", help=", ".join(PACKAGES))
    parser.add_argument("--django", default="6.1", help="Django series (default: %(default)s)")
    parser.add_argument("--jobs", type=int, default=4, help="packages at a time")
    args = parser.parse_args()
    if unknown := set(args.packages) - set(PACKAGES):
        parser.error(f"unknown: {', '.join(sorted(unknown))}. Known: {', '.join(PACKAGES)}")
    CACHE.mkdir(parents=True, exist_ok=True)
    ok = True
    with ThreadPoolExecutor(args.jobs) as pool:
        for passed, line in pool.map(
            lambda name: check(name, args.django), args.packages or PACKAGES
        ):
            print("ok  " if passed else "FAIL", line, flush=True)
            ok = ok and passed
    sys.exit(not ok)


if __name__ == "__main__":
    main()
