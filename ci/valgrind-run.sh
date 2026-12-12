#!/usr/bin/env bash
# Runs inside the ci/valgrind.Dockerfile image with the repo mounted read-only at /host.
# Builds in a private copy so the host's target/, .venv and .so files are never touched.
set -euo pipefail
(cd /host && tar --exclude=./target --exclude=./.venv --exclude=./.cache --exclude=./.git \
    --exclude='*.so' --exclude=__pycache__ -cf - .) | tar -xf - -C /src
cd /src
pip install -q -e . 2>&1 | tail -2
python tests/bench/instructions.py "$@"
