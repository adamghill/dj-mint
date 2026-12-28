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

from .build import _BUILD_MEMO, _BUILD_SEEN, _DETAIL_MEMO
from .evaluate import _ANN_SINGLE, _LAZY_LEFT
from .params import _ANN_PARAMS_MEMO, _PARAM_COMPILERS, _PARAMS_MEMO, _PREFIX_MEMO
from .queryset import LazyQuerySet as LazyQuerySet
from .record import (
    _ANN_CHECK,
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
from .resolve import _LEAF_MEMO, _VFIELD_MEMO
from .stock import (
    _STOCK_ALIAS,
    _STOCK_ANNOTATE,
    _STOCK_DEFER,
    _STOCK_DISTINCT,
    _STOCK_EXCLUDE,
    _STOCK_FILTER,
    _STOCK_GET,
    _STOCK_GETITEM,
    _STOCK_ONLY,
    _STOCK_ORDER_BY,
    _STOCK_PREFETCH,
    _STOCK_REVERSE,
    _STOCK_SELECT_RELATED,
    _STOCK_VALUES,
    _STOCK_VALUES_LIST,
)


def _forget_lazy_shapes(**_details):
    _LAZY_LEFT.clear()
    _PARAM_COMPILERS.clear()
    _LEAF_MEMO.clear()
    _BUILD_MEMO.clear()
    _BUILD_SEEN.clear()
    _ANN_SINGLE.clear()
    _ANN_PARAMS_MEMO.clear()
    _PARAMS_MEMO.clear()
    _DETAIL_MEMO.clear()
    _PREFIX_MEMO.clear()
    _VFIELD_MEMO.clear()
    _ANN_CHECK.clear()


setting_changed.connect(_forget_lazy_shapes)


def _name_like(fn, stock, name):
    # Manager methods are created via @wraps() on the QuerySet method;
    # introspection (and tests asserting __name__ parity) must see stock's.
    fn.__name__ = name
    fn.__qualname__ = f"QuerySet.{name}"
    fn.__doc__ = stock.__doc__
    return fn


def install_lazy():
    QuerySet.filter = _name_like(mint_filter, _STOCK_FILTER, "filter")
    QuerySet.exclude = _name_like(mint_exclude, _STOCK_EXCLUDE, "exclude")
    QuerySet.order_by = _name_like(mint_order_by, _STOCK_ORDER_BY, "order_by")
    QuerySet.reverse = _name_like(mint_reverse, _STOCK_REVERSE, "reverse")
    QuerySet.distinct = _name_like(mint_distinct, _STOCK_DISTINCT, "distinct")
    QuerySet.only = _name_like(mint_only, _STOCK_ONLY, "only")
    QuerySet.prefetch_related = _name_like(
        mint_prefetch_related, _STOCK_PREFETCH, "prefetch_related"
    )
    QuerySet.defer = _name_like(mint_defer, _STOCK_DEFER, "defer")
    QuerySet.__getitem__ = _name_like(mint_getitem, _STOCK_GETITEM, "__getitem__")
    QuerySet.select_related = _name_like(
        mint_select_related, _STOCK_SELECT_RELATED, "select_related"
    )
    QuerySet.values = _name_like(mint_values, _STOCK_VALUES, "values")
    QuerySet.values_list = _name_like(mint_values_list, _STOCK_VALUES_LIST, "values_list")
    QuerySet.annotate = _name_like(mint_annotate, _STOCK_ANNOTATE, "annotate")
    QuerySet.alias = _name_like(mint_alias, _STOCK_ALIAS, "alias")
    QuerySet.get = _name_like(mint_get, _STOCK_GET, "get")


def uninstall_lazy():
    QuerySet.filter = _STOCK_FILTER
    QuerySet.exclude = _STOCK_EXCLUDE
    QuerySet.order_by = _STOCK_ORDER_BY
    QuerySet.reverse = _STOCK_REVERSE
    QuerySet.distinct = _STOCK_DISTINCT
    QuerySet.only = _STOCK_ONLY
    QuerySet.prefetch_related = _STOCK_PREFETCH
    QuerySet.defer = _STOCK_DEFER
    QuerySet.__getitem__ = _STOCK_GETITEM
    QuerySet.select_related = _STOCK_SELECT_RELATED
    QuerySet.values = _STOCK_VALUES
    QuerySet.values_list = _STOCK_VALUES_LIST
    QuerySet.annotate = _STOCK_ANNOTATE
    QuerySet.alias = _STOCK_ALIAS
    QuerySet.get = _STOCK_GET
