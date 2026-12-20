"""Global opt-in: patch Django's own iterables in place."""

import sys

from django.apps import apps
from django.db.models import Model
from django.db.models.fields import related_descriptors
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.signals import class_prepared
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
from .mode import (
    cached_manager_classes,
    stock_mode_manager_factory,
    stock_mode_wrapper,
    unwrap,
    wrap_manager_class,
)
from .single import (
    STOCK_COUNT,
    STOCK_EXECUTE_SQL,
    STOCK_EXISTS,
    mint_count,
    mint_execute_sql,
    mint_exists,
)
from .tzloader import install_tzloader, uninstall_tzloader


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
    # Postgres datetimes: no Python call per value
    install_tzloader()
    # Writes are stock, and so is every queryset Django builds inside one (see mode.py).
    for owner, name in WRITE_ENTRY_POINTS:
        setattr(owner, name, stock_mode_wrapper(owner.__dict__[name]))
    for module, name in RELATED_MANAGER_FACTORIES:
        setattr(module, name, stock_mode_manager_factory(getattr(module, name)))
    if not _wrap_generic_factory():
        # contenttypes' fields module isn't loaded yet (install() ran from settings, before the
        # app registry): wrap its factory as soon as it is, before any model can use it.
        class_prepared.connect(_on_class_prepared, weak=False, dispatch_uid=_GENERIC_UID)
    if apps.models_ready:  # before that, no descriptor can have built a manager class
        for cls in cached_manager_classes():
            wrap_manager_class(cls)


# Django's write entry points (the async variants call these through sync_to_async).
WRITE_ENTRY_POINTS = (
    (Model, "save_base"),
    (Model, "delete"),
    (QuerySet, "update"),
    (QuerySet, "_update"),
    (QuerySet, "delete"),
    (QuerySet, "_raw_delete"),
    (QuerySet, "bulk_create"),
    (QuerySet, "bulk_update"),
)


RELATED_MANAGER_FACTORIES = (
    (related_descriptors, "create_reverse_many_to_one_manager"),
    (related_descriptors, "create_forward_many_to_many_manager"),
)
# Generic relations' factory lives in a module that imports contenttypes' models, so it can only
# be reached once something else has imported it: never import it here.
_GENERIC_MODULE = "django.contrib.contenttypes.fields"
_GENERIC_FACTORY = "create_generic_related_manager"
_GENERIC_UID = "dj_mint.wrap_generic_related_manager"


def _wrap_generic_factory(wrap=True):
    """Wrap (or unwrap) the generic-relation manager factory if its module is loaded."""
    module = sys.modules.get(_GENERIC_MODULE)
    if module is None:
        return False
    factory = getattr(module, _GENERIC_FACTORY)
    setattr(
        module, _GENERIC_FACTORY, stock_mode_manager_factory(factory) if wrap else unwrap(factory)
    )
    return True


def _on_class_prepared(sender, **kwargs):
    if _wrap_generic_factory():
        class_prepared.disconnect(dispatch_uid=_GENERIC_UID)


def uninstall():
    """Restore Django's stock iterables."""
    for cls, stock_iter in STOCK_ITER.items():
        cls.__iter__ = stock_iter
    QuerySet._fetch_all = STOCK_FETCH_ALL
    SQLCompiler.execute_sql = STOCK_EXECUTE_SQL
    QuerySet.count = STOCK_COUNT
    QuerySet.exists = STOCK_EXISTS
    uninstall_lazy()
    uninstall_tzloader()
    for owner, name in WRITE_ENTRY_POINTS:
        setattr(owner, name, unwrap(owner.__dict__[name]))
    for module, name in RELATED_MANAGER_FACTORIES:
        setattr(module, name, unwrap(getattr(module, name)))
    class_prepared.disconnect(dispatch_uid=_GENERIC_UID)
    _wrap_generic_factory(wrap=False)
    if apps.models_ready:
        for cls in cached_manager_classes():
            wrap_manager_class(cls, wrap=False)
