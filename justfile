import? 'adamghill.justfile'
import? '../dotfiles/just/justfile'

src := "python/dj_mint"

# List commands
_default:
    just --list --unsorted --justfile {{ justfile() }} --list-heading $'Available commands:\n'

# Grab default `adamghill.justfile` from GitHub
fetch:
  curl https://raw.githubusercontent.com/adamghill/dotfiles/master/just/justfile > adamghill.justfile

# Build the Rust extension into the venv
build:
    uv run --all-extras maturin develop --release

# Run unit tests (in-memory SQLite)
test *ARGS:
    -uv run --all-extras pytest tests/unit {{ ARGS }}

# Run unit tests on Postgres (host via DJ_MINT_TEST_HOST, default /tmp socket)
test-postgres DB="benchdb":
    -DJ_MINT_TEST_DB=postgres:{{ DB }} uv run --all-extras pytest tests/unit

# Run the full python x django matrix
test-matrix:
    -uv run --all-extras nox -s tests

# Run Django's own test suite under dj_mint (clones the matching django
# source once into .cache/; ARGS = modules, empty = full suite)
test-django-suite *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    ROOT="{{ justfile_directory() }}"
    VERSION=$(uv run --all-extras python -c "import django; print(django.get_version())")
    SRC="$ROOT/.cache/django-$VERSION"
    if [ ! -d "$SRC/tests" ]; then
      git clone --depth 1 --branch "$VERSION" https://github.com/django/django "$SRC"
    fi
    cp "$ROOT/ci/djmint_sqlite.py" "$SRC/tests/"
    # The suite's optional deps (black, docutils, ...); a missing one shows
    # up as errors on both sides of the diff, so install failures are
    # tolerated - same as CI.
    uv pip install -r "$SRC/tests/requirements/py3.txt" || true
    cd "$SRC/tests"
    set +e
    uv run --project "$ROOT" --all-extras python runtests.py \
      --settings=djmint_sqlite --noinput {{ ARGS }} 2>&1 | tee mint.log
    MINT=${PIPESTATUS[0]}
    set -e
    echo "mint runtests exit=$MINT"
    if [ "$MINT" -eq 0 ]; then exit 0; fi
    if ! grep -qE "^(FAIL|ERROR): " mint.log; then
      echo "runtests exited $MINT without FAIL/ERROR lines - crash or env issue" >&2
      exit 1
    fi
    echo "--- failures found; running stock baseline ---"
    uv run --project "$ROOT" --all-extras python runtests.py \
      --settings=test_sqlite --noinput {{ ARGS }} 2>&1 | tee baseline.log
    echo "baseline runtests exit=${PIPESTATUS[0]}"
    uv run --project "$ROOT" python "$ROOT/ci/compare_django_suite.py" \
      baseline.log mint.log "$ROOT/ci/django_suite_allow.txt"

# Run the benchmark suite
bench *ARGS:
    -uv run --all-extras pytest tests/bench --benchmark-only {{ ARGS }}

# Run benchmarks and compare to the last saved run
bench-compare:
    -uv run --all-extras pytest tests/bench --benchmark-only --benchmark-compare

# Run the stock-vs-mint comparison table
bench-table *ARGS:
    -uv run --all-extras python django_orm_bench.py {{ ARGS }}

# Same, with djox as a third column
bench-djox *ARGS:
    -uv run --all-extras --with djox python django_orm_bench.py --djox {{ ARGS }}

# Lint Python
lint:
    -uv run --all-extras ruff check python tests
    -uv run --all-extras ruff format --check python tests

# Format Python
fmt:
    -uv run --all-extras ruff format python tests
    -uv run --all-extras ruff check --fix python tests

# Check types
type *ARGS="python":
    -uv run --all-extras ty check {{ ARGS }}

# Lint Rust
rust:
    cargo fmt --check
    cargo clippy -- -D warnings

# Lint everything, type, and test
check:
    just lint
    just type
    just rust
    just test
