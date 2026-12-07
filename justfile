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
    -uv run --all-extras python tests/test_dj_mint.py {{ ARGS }}

# Run unit tests on Postgres (host via DJ_MINT_TEST_HOST, default /tmp socket)
test-postgres DB="benchdb":
    -DJ_MINT_TEST_DB=postgres:{{ DB }} uv run --all-extras python tests/test_dj_mint.py

# Run the full python x django matrix
test-matrix:
    -uv run --all-extras nox -s tests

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
