import? 'adamghill.justfile'
import? '../dotfiles/just/justfile'

src := "python/dj_mint"

# List commands
_default:
    just --list --unsorted --justfile {{ justfile() }} --list-heading $'Available commands:\n'

# Grab default `adamghill.justfile` from GitHub
fetch:
  curl https://raw.githubusercontent.com/adamghill/dotfiles/master/just/justfile > adamghill.justfile

# Set up .venv and build the Rust extension into it; re-run after any change under src/
sync:
    uv sync
    uv run maturin develop --release

# Run unit tests (in-memory SQLite)
test *ARGS:
    uv run pytest tests/unit {{ ARGS }}

# Run unit tests on Postgres (host via DJ_MINT_TEST_HOST, default /tmp socket)
test-postgres DB="benchdb":
    DJ_MINT_TEST_DB=postgres:{{ DB }} uv run pytest tests/unit

# Django release series the library supports; `test-django-suite-all` runs each one
django_series := "5.2 6.0 6.1"

# Tests the release installed in .venv (or in $SUITE_PY's venv). Its source is cloned into .cache/
# once, from a local Django checkout at $DJANGO_SRC if set, otherwise from GitHub.
# Run Django's own test suite under dj_mint (ARGS = modules, empty = full suite)
test-django-suite *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    ROOT="{{ justfile_directory() }}"
    [ -n "${SUITE_PY:-}" ] || uv sync -q
    PY="${SUITE_PY:-$ROOT/.venv/bin/python}"
    VERSION=$("$PY" -c "import django; print(django.get_version())")
    SRC="$ROOT/.cache/django-$VERSION"
    if [ ! -d "$SRC/tests" ]; then
      if [ -n "${DJANGO_SRC:-}" ] && [ -d "$DJANGO_SRC/.git" ]; then
        git -C "$DJANGO_SRC" rev-parse -q --verify "refs/tags/$VERSION" >/dev/null \
          || git -C "$DJANGO_SRC" fetch --quiet origin tag "$VERSION"
        git clone --quiet --depth 1 --branch "$VERSION" "file://$DJANGO_SRC" "$SRC"
      else
        git clone --depth 1 --branch "$VERSION" https://github.com/django/django "$SRC"
      fi
    fi
    cp "$ROOT/ci/djmint_sqlite.py" "$SRC/tests/"
    # The suite's optional deps (black, docutils, ...); a missing one shows
    # up as errors on both sides of the diff, so install failures are
    # tolerated - same as CI.
    uv pip install -q --python "$PY" -r "$SRC/tests/requirements/py3.txt" || true
    cd "$SRC/tests"
    set +e
    "$PY" runtests.py \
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
    "$PY" runtests.py \
      --settings=test_sqlite --noinput {{ ARGS }} 2>&1 | tee baseline.log
    echo "baseline runtests exit=${PIPESTATUS[0]}"
    "$PY" "$ROOT/ci/compare_django_suite.py" \
      baseline.log mint.log "$ROOT/ci/django_suite_allow.txt"

# Each series gets its own venv under .cache/, with that series' latest release.
# Run Django's own test suite on every series in django_series (ARGS = modules)
test-django-suite-all *ARGS:
    #!/usr/bin/env bash
    set -uo pipefail
    ROOT="{{ justfile_directory() }}"
    FAILED=()
    for SERIES in {{ django_series }}; do
      VENV="$ROOT/.cache/venv-django-$SERIES"
      echo "=== Django $SERIES ==="
      [ -x "$VENV/bin/python" ] || uv venv -q --python "$ROOT/.venv/bin/python" "$VENV"
      if ! uv pip install -q --python "$VENV/bin/python" --upgrade \
          -e "$ROOT" "django~=$SERIES.0" tblib; then
        FAILED+=("$SERIES (install)"); continue
      fi
      SUITE_PY="$VENV/bin/python" just --justfile "{{ justfile() }}" test-django-suite {{ ARGS }} \
        || FAILED+=("$SERIES")
    done
    if [ ${#FAILED[@]} -gt 0 ]; then echo "FAILED: ${FAILED[*]}" >&2; exit 1; fi
    echo "all passed: {{ django_series }}"

# Run the benchmark suite
bench *ARGS:
    uv run pytest tests/bench --benchmark-only {{ ARGS }}

# Fixed per-query cost vs per-row cost, stock vs mint (fit of t = a + b*n); --quick for a smoke run
bench-scaling *ARGS:
    uv run python tests/bench/scaling.py {{ ARGS }}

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

# Lint Python
lint:
    .venv/bin/ruff check python tests ci
    .venv/bin/ruff format --check python tests ci

# Format Python
fmt:
    .venv/bin/ruff format python tests ci
    .venv/bin/ruff check --fix python tests ci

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
