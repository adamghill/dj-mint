"""Global opt-in: patch Django's own iterables in place."""

from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.sql.compiler import SQLCompiler

from .iterables import (
    STOCK_FETCH_ALL,
    STOCK_ITER,
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
    _fetch_all,
)
from .lazy import install_lazy, uninstall_lazy
from .single import (
    STOCK_COUNT,
    STOCK_EXECUTE_SQL,
    STOCK_EXISTS,
    mint_count,
    mint_execute_sql,
    mint_exists,
)


def install(lazy=True):
    """Route Django's stock row iterables through dj_mint, globally.

    Patches ModelIterable/ValuesIterable/ValuesListIterable/
    FlatValuesListIterable.__iter__ in place instead of rebinding the module
    names, so class identity is unchanged: issubclass() checks in Django
    (in_bulk(), prefetch_related()) and third-party iterable subclasses keep
    working, and pickled querysets don't reference dj_mint. Querysets dj_mint
    can't prove safe fall back to the stock logic per iteration.

    Called automatically when dj_mint is in INSTALLED_APPS (see apps.py);
    idempotent. uninstall() restores the stock methods. `lazy=False` leaves out the lazy
    queryset layer (the part that re-implements Django's query building).
    """
    ModelIterable.__iter__ = MintModelIterable.__iter__  # ty: ignore[invalid-assignment]
    ValuesIterable.__iter__ = MintValuesIterable.__iter__
    ValuesListIterable.__iter__ = MintValuesListIterable.__iter__
    FlatValuesListIterable.__iter__ = MintFlatValuesListIterable.__iter__
    # _fetch_all() materialises anyway, so it can take the native list
    # directly and skip the __iter__ generator entirely.
    QuerySet._fetch_all = _fetch_all
    # count()/exists()/aggregate() funnel through execute_sql(SINGLE); the
    # shape cache skips as_sql() on repeated same-shape reads. count() and
    # exists() additionally skip building their second Query entirely.
    SQLCompiler.execute_sql = mint_execute_sql
    SQLCompiler.execute_sql.__name__ = "execute_sql"
    QuerySet.count = mint_count
    QuerySet.count.__name__ = "count"
    QuerySet.count.__doc__ = STOCK_COUNT.__doc__
    QuerySet.exists = mint_exists
    QuerySet.exists.__name__ = "exists"
    QuerySet.exists.__doc__ = STOCK_EXISTS.__doc__
    # Whitelisted queryset builders (filter/exclude/order_by/reverse/[a:b])
    # record ops on a LazyQuerySet instead of building a Query; evals map
    # the ops onto the shape cache without materializing anything.
    if lazy:
        install_lazy()
    else:
        uninstall_lazy()


def uninstall():
    """Restore Django's stock iterables."""
    for cls, stock_iter in STOCK_ITER.items():
        cls.__iter__ = stock_iter
    QuerySet._fetch_all = STOCK_FETCH_ALL
    SQLCompiler.execute_sql = STOCK_EXECUTE_SQL
    QuerySet.count = STOCK_COUNT
    QuerySet.exists = STOCK_EXISTS
    uninstall_lazy()
