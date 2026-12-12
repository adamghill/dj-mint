# Linux + valgrind, for tests/bench/instructions.py on machines where valgrind doesn't run
# (Apple Silicon macOS). Used by `just bench-instructions-docker`; source is copied in at run time.
FROM python:3.13-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends valgrind build-essential curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
ENV PATH=/root/.cargo/bin:$PATH
RUN pip install --no-cache-dir maturin "django>=6.1,<7.0" pytest pytest-django
WORKDIR /src
