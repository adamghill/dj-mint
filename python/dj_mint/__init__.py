"""
dj_mint - a Rust fast path for Django ORM reads.

Django still builds the Query, compiles the SQL and runs it on its own connection; dj_mint
replaces the per-row work (converters + Model.from_db, values()/values_list() emission) with a
Rust function, and skips repeated Query construction/compilation for queries of the same
*shape* (see compiler.py and lazy.py). Transactions, pooling, routers, the test runner and
every backend keep working because they are untouched.

Safety: the fast path is only taken when it can produce output identical to stock Django;
anything else falls back to the stock code per call (`ineligible_reason()` says why for the
model-instance path; iterables record it in `.last_reason`).

Usage:

    # global: every model, manager, values()/values_list() and prefetch
    INSTALLED_APPS = [..., "dj_mint"]

    # or manually, e.g. outside a project/app context:
    import dj_mint; dj_mint.install()

    # or opt in per queryset / per manager:
    qs = Book.objects.all();  qs._iterable_class = dj_mint.MintModelIterable
    class Book(models.Model):
        objects = dj_mint.MintQuerySet.as_manager()

`HydrateOnlyModelIterable` / `HydrateOnlyPyModelIterable` / `hydrate_py` are benchmark
scaffolding (they isolate how much of the win comes from Rust, converters, etc.) and live in
`dj_mint.iterables` / `dj_mint.hydration`, not here.
"""

from .eligibility import ineligible_reason
from .exceptions import IneligibleError
from .hydration import hydrate_rows, hydrate_rust
from .iterables import (
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
)
from .patching import install, uninstall
from .queryset import MintQuerySet
from .serialization import serialize, to_json
from .stats import stats

__all__ = [
    "IneligibleError",
    "MintFlatValuesListIterable",
    "MintModelIterable",
    "MintQuerySet",
    "MintValuesIterable",
    "MintValuesListIterable",
    "hydrate_rows",
    "hydrate_rust",
    "ineligible_reason",
    "install",
    "serialize",
    "stats",
    "to_json",
    "uninstall",
]
