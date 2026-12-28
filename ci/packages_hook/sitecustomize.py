"""Turns dj_mint on in a third-party test suite without editing it (ci/test_packages.py).

Python imports `sitecustomize` at startup, so this reaches subprocesses and parallel workers too.
"""

import os
import sys
from pathlib import Path

if os.environ.get("DJ_MINT_PATH"):
    import django

    stock_setup = django.setup

    def setup(*args, **kwargs):
        stock_setup(*args, **kwargs)
        sys.path.append(os.environ["DJ_MINT_PATH"])
        import dj_mint
        from dj_mint.cache import ShapeCache

        dj_mint.install()
        stock_put = ShapeCache.put

        def put(self, key, value):
            Path(os.environ["DJ_MINT_USED"]).touch()  # proof that it served this suite's queries
            ShapeCache.put = stock_put
            return stock_put(self, key, value)

        ShapeCache.put = put

    django.setup = setup
