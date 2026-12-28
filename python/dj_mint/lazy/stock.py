"""Django's own QuerySet methods, as they were before install_lazy() replaced them."""

from django.db.models.query import QuerySet

STOCK_FILTER = QuerySet.filter
STOCK_EXCLUDE = QuerySet.exclude
STOCK_ORDER_BY = QuerySet.order_by
STOCK_SELECT_RELATED = QuerySet.select_related
STOCK_VALUES = QuerySet.values
STOCK_VALUES_LIST = QuerySet.values_list
STOCK_REVERSE = QuerySet.reverse
STOCK_DISTINCT = QuerySet.distinct
STOCK_ONLY = QuerySet.only
STOCK_PREFETCH = QuerySet.prefetch_related
STOCK_DEFER = QuerySet.defer
STOCK_GETITEM = QuerySet.__getitem__
STOCK_ANNOTATE = QuerySet.annotate
STOCK_ALIAS = QuerySet.alias
STOCK_GET = QuerySet.get
STOCK_FIRST = QuerySet.first
STOCK_LAST = QuerySet.last
