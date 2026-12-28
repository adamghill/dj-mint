"""Django's own QuerySet methods, as they were before install_lazy() replaced them."""

from django.db.models.query import QuerySet

_STOCK_FILTER = QuerySet.filter
_STOCK_EXCLUDE = QuerySet.exclude
_STOCK_ORDER_BY = QuerySet.order_by
_STOCK_SELECT_RELATED = QuerySet.select_related
_STOCK_VALUES = QuerySet.values
_STOCK_VALUES_LIST = QuerySet.values_list
_STOCK_REVERSE = QuerySet.reverse
_STOCK_DISTINCT = QuerySet.distinct
_STOCK_ONLY = QuerySet.only
_STOCK_PREFETCH = QuerySet.prefetch_related
_STOCK_DEFER = QuerySet.defer
_STOCK_GETITEM = QuerySet.__getitem__
_STOCK_ANNOTATE = QuerySet.annotate
_STOCK_ALIAS = QuerySet.alias
_STOCK_GET = QuerySet.get
_STOCK_FIRST = QuerySet.first
_STOCK_LAST = QuerySet.last
