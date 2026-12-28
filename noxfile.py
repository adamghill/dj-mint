"""Test matrix: py3.11-3.15 x django 5.2/6.0/6.1.

    nox -s tests        # the whole supported matrix
    nox -s tests-3.13   # one interpreter, all django versions
    nox -s lint rust    # ruff / cargo fmt + clippy

Building the wheel needs a Rust toolchain (cargo) on PATH.
Set DJ_MINT_TEST_DB=postgres:NAME (and DJ_MINT_TEST_HOST) to run on Postgres.
"""

import nox

nox.options.default_venv_backend = "uv"

# (python, django) pairs Django itself supports
_MATRIX = {
    "3.11": ["django>=5.2,<6.0"],
    "3.12": ["django>=5.2,<6.0", "django>=6.0,<6.1", "django>=6.1,<7.0"],
    "3.13": ["django>=5.2,<6.0", "django>=6.0,<6.1", "django>=6.1,<7.0"],
    "3.14": ["django>=5.2,<6.0", "django>=6.0,<6.1", "django>=6.1,<7.0"],
    "3.15": ["django>=6.1,<7.0"],
}
_DJANGOS = sorted({d for v in _MATRIX.values() for d in v})


@nox.session(python=list(_MATRIX))
@nox.parametrize("django", _DJANGOS)
def tests(session, django):
    if django not in _MATRIX[session.python]:
        session.skip(f"django {django} doesn't support python {session.python}")
    session.install("maturin", django, "pytest", "pytest-django", "hypothesis", "tzdata", "psycopg[binary]")
    session.install("-e", ".")
    session.run("pytest", "tests/unit", *session.posargs)


@nox.session
def bench(session):
    """pytest-benchmark suite: per-workload stock-vs-mint benchmarks plus the
    fast-path eligibility catalog. --benchmark-compare for history."""
    session.install(
        "maturin", "django>=6.1", "pytest", "pytest-django", "pytest-benchmark", "psycopg[binary]",
        "django-auto-prefetch",
    )
    session.install("-e", ".")
    session.run("pytest", "tests/bench", "-v", "--benchmark-group-by=param:impl", *session.posargs)


@nox.session
def lint(session):
    session.install("ruff")
    session.run("ruff", "check", "python", "tests")
    session.run("ruff", "format", "--check", "python", "tests")


@nox.session
def rust(session):
    session.run("cargo", "fmt", "--check", external=True)
    session.run("cargo", "clippy", "--", "-D", "warnings", external=True)
