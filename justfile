import? '../django-lib-conventions/django-suite.justfile'
import? '../django-lib-conventions/release.justfile'

src := "python/dj_mint"

# List commands
_default:
    just --list --unsorted --justfile {{ justfile() }} --list-heading $'Available commands:\n'

# Set up .venv and build the Rust extension into it; re-run after any change under src/
sync:
    uv sync
    uv run maturin develop --release
    uvx prek install

# Run unit tests (in-memory SQLite)
test *ARGS:
    uv run pytest tests/unit {{ ARGS }}

# The lines and branches the tests miss: test them, delete them, or leave them on purpose
coverage *ARGS:
    .venv/bin/python -m pytest tests/unit --cov=dj_mint {{ ARGS }}

# Run unit tests on Postgres (host via DJ_MINT_TEST_HOST, default /tmp socket)
test-postgres DB="benchdb":
    DJ_MINT_TEST_DB=postgres:{{ DB }} uv run pytest tests/unit

# Django's own test suite: test-django-suite, test-django-suite-all (django-lib-conventions'
# django-suite.justfile)
suite_settings := "djmint_sqlite"
suite_runtests_args := ""
suite_packages := ""

# Third-party packages' own test suites, stock vs dj-mint. e.g. `just test-packages --django 5.2 mptt`
test-packages *ARGS:
    uv run python ci/test_packages.py {{ ARGS }}

# Run the benchmark suite
bench *ARGS:
    uv run pytest tests/bench --benchmark-only {{ ARGS }}

# Fixed per-query cost vs per-row cost, stock vs mint (fit of t = a + b*n); --quick for a smoke run
bench-scaling *ARGS:
    uv run python tests/bench/scaling.py {{ ARGS }}

# dj-mint with django-auto-prefetch and Django 6.1's fetch modes; --quick for a smoke run
bench-fetching *ARGS:
    uv run python tests/bench/fetching.py {{ ARGS }}

# Deterministic gates: Python call counts per query / per row (exact; no timing noise)
bench-calls:
    uv run pytest tests/bench/test_calls.py tests/bench/test_scaling_tools.py --benchmark-disable

# CPU instruction counts under callgrind (Linux + valgrind only)
bench-instructions *ARGS:
    uv run python tests/bench/instructions.py {{ ARGS }}

# callgrind instruction counts inside a Linux container (valgrind doesn't run on Apple Silicon)
bench-instructions-docker *ARGS:
    docker build -q -t dj-mint-valgrind -f ci/valgrind.Dockerfile ci
    docker run --rm -v "{{ justfile_directory() }}":/host:ro dj-mint-valgrind /host/ci/valgrind-run.sh {{ ARGS }}

# The CI matrix (python x django) locally, via nox + uv. e.g. `just matrix`, `just matrix -s tests-3.13`
matrix *ARGS="-s tests":
    uvx nox {{ ARGS }}

# Run benchmarks and compare to the last saved run
bench-compare:
    uv run pytest tests/bench --benchmark-only --benchmark-compare

# Run the stock-vs-mint comparison table
bench-table *ARGS:
    uv run python django_orm_bench.py {{ ARGS }}

# Same, with djox as a third column
bench-djox *ARGS:
    uv run --with djox python django_orm_bench.py --djox {{ ARGS }}

# Flamegraph of one benchmark, Rust frames included on macOS. e.g. `just profile wide+filter/mint_list --rows 100`
profile TARGET="wide/mint_list" *ARGS="":
    env -u PYTHONDONTWRITEBYTECODE uv run --with chronon-profiler python django_orm_bench.py --flamegraph {{ TARGET }} {{ ARGS }}

# Lint Python
lint:
    .venv/bin/ruff check python tests ci
    .venv/bin/ruff format --check python tests ci

# Format Python
fmt:
    .venv/bin/ruff format python tests ci
    .venv/bin/ruff check --fix python tests ci

# Functions with a cyclomatic complexity over MAX: a reason to look, not to split. Never fails
complexity MAX="10":
    .venv/bin/ruff check --select C901 --config "lint.mccabe.max-complexity={{ MAX }}" --output-format concise --exit-zero python

# Check types
type *ARGS="python":
    .venv/bin/ty check {{ ARGS }}

# Lint Rust
rust:
    cargo fmt --check
    cargo clippy -- -D warnings

# Build the release's abi3 wheel (this platform) and the sdist into dist/
build:
    rm -rf dist
    uv run maturin build --release --features abi3 --out dist
    uv run maturin sdist --out dist

# Lint everything, type, and test
check:
    just lint
    just type
    just rust
    just test
