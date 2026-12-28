"""Lazy querysets: record filter(), order_by(), [a:b], ... instead of building a Query.

A recorded call adds an op to a LazyQuerySet, a real QuerySet subclass. Evaluating it turns the
ops into the shape query_shape() would give the real Query and looks that up in SHAPE_CACHE, so a
hit builds no Query at all. Anything not recorded reads `.query`, which replays the ops onto a
real queryset first, so stock semantics follow.

In the order a query goes through them. Each module imports only from those below it:

    record      the patched QuerySet methods: record an op, or hand the call to stock
    queryset    LazyQuerySet, and which querysets may become one
    evaluate    rows, count() and exists(): serve a cached shape, or fill it
    build       ops -> shape
    params      specs -> SQL parameters
    resolve     filter() arguments -> specs (field, joins, lookup)
    keys        exact content keys for the memos
    stock       Django's own methods, saved before they are replaced

Safety: the first evaluation of a shape replays the ops and checks that the shape equals
query_shape(realized.query) and that the parameters are same_values() as the compiled ones. If
either differs, Django serves that chain from then on. SQL always comes from Django's as_sql().
"""

from django.core.signals import setting_changed
from django.db.models.query import QuerySet

from .build import BUILD_MEMO, BUILD_SEEN, DETAIL_MEMO
from .evaluate import ANN_SINGLE, LAZY_LEFT
from .params import ANN_PARAMS_MEMO, PARAM_COMPILERS, PARAMS_MEMO, PREFIX_MEMO
from .queryset import LazyQuerySet as LazyQuerySet
from .record import (
    ANN_CHECK,
    mint_alias,
    mint_annotate,
    mint_defer,
    mint_distinct,
    mint_exclude,
    mint_filter,
    mint_get,
    mint_getitem,
    mint_only,
    mint_order_by,
    mint_prefetch_related,
    mint_reverse,
    mint_select_related,
    mint_values,
    mint_values_list,
)
from .resolve import LEAF_MEMO, VFIELD_MEMO
from .stock import (
    STOCK_ALIAS,
    STOCK_ANNOTATE,
    STOCK_DEFER,
    STOCK_DISTINCT,
    STOCK_EXCLUDE,
    STOCK_FILTER,
    STOCK_GET,
    STOCK_GETITEM,
    STOCK_ONLY,
    STOCK_ORDER_BY,
    STOCK_PREFETCH,
    STOCK_REVERSE,
    STOCK_SELECT_RELATED,
    STOCK_VALUES,
    STOCK_VALUES_LIST,
)


def _forget_lazy_shapes(**_details):
    LAZY_LEFT.clear()
    PARAM_COMPILERS.clear()
    LEAF_MEMO.clear()
    BUILD_MEMO.clear()
    BUILD_SEEN.clear()
    ANN_SINGLE.clear()
    ANN_PARAMS_MEMO.clear()
    PARAMS_MEMO.clear()
    DETAIL_MEMO.clear()
    PREFIX_MEMO.clear()
    VFIELD_MEMO.clear()
    ANN_CHECK.clear()


setting_changed.connect(_forget_lazy_shapes)


def _name_like(fn, stock, name):
    # Manager methods are created via @wraps() on the QuerySet method;
    # introspection (and tests asserting __name__ parity) must see stock's.
    fn.__name__ = name
    fn.__qualname__ = f"QuerySet.{name}"
    fn.__doc__ = stock.__doc__
    return fn


def install_lazy():
    QuerySet.filter = _name_like(mint_filter, STOCK_FILTER, "filter")
    QuerySet.exclude = _name_like(mint_exclude, STOCK_EXCLUDE, "exclude")
    QuerySet.order_by = _name_like(mint_order_by, STOCK_ORDER_BY, "order_by")
    QuerySet.reverse = _name_like(mint_reverse, STOCK_REVERSE, "reverse")
    QuerySet.distinct = _name_like(mint_distinct, STOCK_DISTINCT, "distinct")
    QuerySet.only = _name_like(mint_only, STOCK_ONLY, "only")
    QuerySet.prefetch_related = _name_like(
        mint_prefetch_related, STOCK_PREFETCH, "prefetch_related"
    )
    QuerySet.defer = _name_like(mint_defer, STOCK_DEFER, "defer")
    QuerySet.__getitem__ = _name_like(mint_getitem, STOCK_GETITEM, "__getitem__")
    QuerySet.select_related = _name_like(
        mint_select_related, STOCK_SELECT_RELATED, "select_related"
    )
    QuerySet.values = _name_like(mint_values, STOCK_VALUES, "values")
    QuerySet.values_list = _name_like(mint_values_list, STOCK_VALUES_LIST, "values_list")
    QuerySet.annotate = _name_like(mint_annotate, STOCK_ANNOTATE, "annotate")
    QuerySet.alias = _name_like(mint_alias, STOCK_ALIAS, "alias")
    QuerySet.get = _name_like(mint_get, STOCK_GET, "get")


def uninstall_lazy():
    QuerySet.filter = STOCK_FILTER
    QuerySet.exclude = STOCK_EXCLUDE
    QuerySet.order_by = STOCK_ORDER_BY
    QuerySet.reverse = STOCK_REVERSE
    QuerySet.distinct = STOCK_DISTINCT
    QuerySet.only = STOCK_ONLY
    QuerySet.prefetch_related = STOCK_PREFETCH
    QuerySet.defer = STOCK_DEFER
    QuerySet.__getitem__ = STOCK_GETITEM
    QuerySet.select_related = STOCK_SELECT_RELATED
    QuerySet.values = STOCK_VALUES
    QuerySet.values_list = STOCK_VALUES_LIST
    QuerySet.annotate = STOCK_ANNOTATE
    QuerySet.alias = STOCK_ALIAS
    QuerySet.get = STOCK_GET
