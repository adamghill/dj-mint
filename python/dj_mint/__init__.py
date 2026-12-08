"""
dj_mint - prototype fast path for Django's row -> model-instance step.

What it is: a QuerySet iterable (HydrateOnlyModelIterable) that lets Django do everything it normally does
(build the query, compile the SQL, run it on Django's own connection, apply Django's converters)
and only replaces the final step, ModelIterable's per-row `Model.from_db(...)`, with a Rust function
that allocates the instance and fills __dict__ and _state directly.

What it is NOT: a new connection layer, a new query compiler, or an async engine. Transactions,
pooling, routers, the test runner, middleware and every backend keep working because they are
untouched. The price is that the Rust step only sees what Django's driver already produced
(post-converter Python values), so it cannot speed up driver decoding or converters.

Safety: it only takes the fast path when it can prove the result is identical to from_db(); anything
else falls back to stock ModelIterable. See `ineligible_reason()`.

Usage:

    # global: every model, manager, values()/values_list() and prefetch
    INSTALLED_APPS = [..., "dj_mint"]

    # or manually, e.g. outside a project/app context:
    import dj_mint; dj_mint.install()

    # or opt in per queryset / per manager:
    qs = Book.objects.all();  qs._iterable_class = dj_mint.MintModelIterable
    class Book(models.Model):
        objects = dj_mint.MintQuerySet.as_manager()
"""

from .eligibility import ineligible_reason
from .exceptions import IneligibleError
from .hydration import hydrate_py, hydrate_rows, hydrate_rust
from .iterables import (
    HydrateOnlyModelIterable,
    HydrateOnlyPyModelIterable,
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
)
from .patching import install, uninstall
from .queryset import MintQuerySet
from .serialization import serialize, to_json

__all__ = [
    "HydrateOnlyModelIterable",
    "HydrateOnlyPyModelIterable",
    "IneligibleError",
    "MintFlatValuesListIterable",
    "MintModelIterable",
    "MintQuerySet",
    "MintValuesIterable",
    "MintValuesListIterable",
    "hydrate_py",
    "hydrate_rows",
    "hydrate_rust",
    "ineligible_reason",
    "install",
    "serialize",
    "to_json",
    "uninstall",
]

# Set dj_mint.STRICT = True (e.g. in test settings) to raise instead of silently
# re-running a query when a fast-path invariant fails *after* execute_sql();
# those paths should be unreachable for querysets ineligible_reason() accepts.
# Read at fallback time, so assign it on the package, not via `from` imports.
STRICT = False
