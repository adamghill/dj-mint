"""The patched QuerySet methods: record an op on a LazyQuerySet, or hand the call to stock."""

import datetime
import warnings
from decimal import Decimal
from itertools import chain
from uuid import UUID

from django.core.exceptions import FieldDoesNotExist
from django.db.models import FilteredRelation, Prefetch, Q
from django.db.models.constants import LOOKUP_SEP
from django.db.models.expressions import (
    Col,
    Expression,
    OuterRef,
    ResolvedOuterRef,
    Subquery,
    Value,
)
from django.db.models.query import (
    MAX_GET_RESULTS,
    FlatValuesListIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.sql.query import Query

from ..cache import ShapeCache
from ..iterables import DEFAULT_FETCH_MODE
from ..mode import MODE
from ..shape import BAD_DETAIL
from .keys import _MISS, _expr_key
from .queryset import _NESTED, LazyQuerySet, _lazy_class_for, _stock_values_expressions
from .resolve import _ann_exprs, _ops_sliced, _resolve_q, _resolve_specs, _resolve_values_fields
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


def _in_stock_mode(stock, qs, *args, **kwargs):
    """`stock(qs, ...)` on a real queryset: a builder called in stock mode (inside a write)."""
    return stock(qs._realize() if isinstance(qs, LazyQuerySet) else qs, *args, **kwargs)


def mint_filter(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_FILTER, self, *args, **kwargs)
    return _lazy_or_stock(self, "filter", _STOCK_FILTER, args, kwargs)


def mint_exclude(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_EXCLUDE, self, *args, **kwargs)
    return _lazy_or_stock(self, "exclude", _STOCK_EXCLUDE, args, kwargs)


def _is_iterator(v):
    """A self-iterable (generator, map, iter()) - one pass, then exhausted.
    Leaf resolution probes instantiate lookups whose prep iterates the rhs;
    if resolution then bails - or the op records - stock must still see the
    values, so iterators are materialized before resolution."""
    if isinstance(v, QuerySet):
        # Not an iterator, and asking a LazyQuerySet for an attribute it lacks realizes it.
        return False
    return hasattr(v, "__next__") and hasattr(v, "__iter__")


def _norm_q(q):
    """q, or a clone with iterator leaf rhs replaced by lists. The clone
    keeps the user's Q untouched (it may be reused)."""
    need = False
    children = []
    for child in q.children:
        if isinstance(child, Q):
            sub = _norm_q(child)
            children.append(sub)
            need = need or sub is not child
        elif isinstance(child, tuple) and len(child) == 2 and _is_iterator(child[1]):
            children.append((child[0], list(child[1])))
            need = True
        else:
            children.append(child)
    if not need:
        return q
    clone = q.copy()
    clone.children = children
    return clone


# Exact types that are neither subqueries nor iterators: the per-value checks below skip them.
_PLAIN_RHS = frozenset(
    (
        int,
        str,
        bool,
        float,
        type(None),
        list,
        tuple,
        Decimal,
        UUID,
        datetime.date,
        datetime.datetime,
    )
)


def _lazy_or_stock(qs, kind, stock, args, kwargs, lazy_class=None):
    # A subquery value (OuterRef, a queryset for __in, Exists/Subquery) never records: skip the
    # resolution attempt. isinstance only - probing a LazyQuerySet would realize it. Inline loops:
    # this runs on every filter().
    subquery = False
    iterators = False
    for v in kwargs.values():
        if type(v) in _PLAIN_RHS:
            continue
        if isinstance(v, _SUBQUERY_TYPES):
            subquery = True
            break
        if not iterators and _is_iterator(v):
            iterators = True
    else:
        for a in args:
            if isinstance(a, _SUBQUERY_TYPES):
                subquery = True
                break
    # A queryset in the deferred-filter pipeline (related_descriptors) or
    # with cloning disabled keeps stock semantics; flags travel to the
    # realized object for the call.
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if not getattr(qs, "_cloning_enabled", True):
            # Cloning-disabled filter mutates self's query and returns self.
            q = Q(*args, **kwargs)
            qs.query.add_q(~q if kind == "exclude" else q)
            return qs
        if qs._realized is not None or subquery:
            return stock(qs._realize(), *args, **kwargs)
        sliced = _ops_sliced(qs._lazy_ops)
        clean = True
        ann = _ann_exprs(qs._lazy_ops)
    else:
        if not getattr(qs, "_cloning_enabled", True) or subquery:
            return stock(qs, *args, **kwargs)
        if lazy_class is None and (lazy_class := _lazy_class_for(qs)) is None:
            # Nothing can record on this base: stock does its own validation (same raises,
            # slice check included), so skip resolving the kwargs.
            return stock(qs, *args, **kwargs)
        sliced = qs.query.is_sliced
        clean = True
        ann = None
    if (args or kwargs) and sliced:
        raise TypeError("Cannot filter a query once a slice has been taken.")
    # Materialize iterator rhs before resolution: spec probes (In, Range and
    # friends iterate the rhs in their ctor) would otherwise leave exhausted
    # iterators for the stock fallback or the recorded op's replay.
    if iterators:
        kwargs = {name: list(v) if _is_iterator(v) else v for name, v in kwargs.items()}
    if args:
        args = tuple(_norm_q(a) if isinstance(a, Q) else a for a in args)
    resolved = _resolve_specs(qs.model, kwargs, ann) if kwargs else ((), dict(kwargs))
    ok = resolved is not None
    if ok:
        q_items = []
        for arg in args:
            if not isinstance(arg, Q):
                ok = False
                break
            tree = _resolve_q(qs.model, arg, ann)
            if tree is None:
                ok = False
                break
            q_items.append(tree)
    if not ok or not clean:
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        return stock(target, *args, **kwargs)
    specs, norm_kwargs = resolved
    op = (kind, args, norm_kwargs, tuple(q_items) + tuple(specs))
    if isinstance(qs, LazyQuerySet):
        return type(qs)(qs._lazy_base, qs._lazy_ops + (op,))
    assert lazy_class is not None  # a plain base that can't record returned above
    return lazy_class(qs, (op,))


def mint_annotate(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ANNOTATE, self, *args, **kwargs)
    if getattr(_NESTED, "stock_annotate", False):
        _NESTED.stock_annotate = False  # only the immediate call; expressions may nest others
        return _STOCK_ANNOTATE(self, *args, **kwargs)
    return _lazy_annotate(self, args, kwargs, True)


def mint_alias(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ALIAS, self, *args, **kwargs)
    return _lazy_annotate(self, args, kwargs, False)


_FIELD_NAMES = {}


def _field_names(model):
    """_annotate()'s `names` set: every (name, attname) pair on the model,
    for the annotation-alias-vs-field conflict check."""
    names = _FIELD_NAMES.get(model)
    if names is None:
        names = _FIELD_NAMES[model] = set(
            chain.from_iterable(
                (f.name, f.attname) if hasattr(f, "attname") else (f.name,)
                for f in model._meta.get_fields()
            )
        )
    return names


# Keyed on (model, prior aliases+expr keys, new aliases+expr keys, select), holding
# the exception or None: add_annotation()'s resolve_expression() raises at
# .annotate() call time (bad F refs, aggregate-in-aggregate, unresolvable
# names), so replaying it on a scratch Query reproduces the exact raises.
_ANN_CHECK = ShapeCache()


def _check_annotations(model, prior, items, select):
    """Resolve the new annotations on a scratch Query, or raise whatever
    add_annotation() raises. Returns {alias: resolved_expr} for the new
    items.

    Two reasons the op must store the RESOLVED exprs rather than the raw
    user args:
    - resolve_expression() runs at annotate() call time in stock; time-bound
    state it consumes (register_lookup contexts, the current queryset's
      annotations) is gone by eval, so the replay must re-resolve already-
      resolved exprs, not raw F() strings.
    - resolve_ref() hands other exprs the entries of query.annotations;
      raw F() objects there lack output_field/contains_aggregate and break
      downstream resolution.
    prior = (alias, expr, select) triples from earlier annotate ops."""
    key = (
        model,
        tuple((a, _expr_key(e), s) for a, e, s in prior),
        tuple((a, _expr_key(e)) for a, e in items),
        select,
    )
    if any(k is BAD_DETAIL for part in key[1:3] for k in (p[1] for p in part)):
        # An expression without an exact key: one shared sentinel would make every such
        # annotation another's memo slot (and serve its resolved expressions). Don't memoize.
        key = None
        ent = _MISS
    else:
        try:
            ent = _ANN_CHECK.get(key, _MISS)
        except TypeError:
            key = None
            ent = _MISS
    if ent is _MISS:
        q = Query(model)
        try:
            # add_annotation() warns/raises per call (check_alias, % alias
            # deprecation); the record path handles that timing - suppress
            # the scratch's copies so only the raises are reproduced here.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for a, e, s in prior:
                    q.add_annotation(e, a, select=s)
                for a, e in items:
                    q.add_annotation(e, a, select=select)
        except Exception as exc:  # noqa: BLE001 - replay whatever stock raises, verbatim
            ent = exc
        else:
            ent = q.annotations
        if key is not None:
            _ANN_CHECK.put(key, ent)
    if isinstance(ent, BaseException):
        raise ent
    return ent


_SCRATCH_QUERIES: dict = {}  # model -> a Query to run Query.check_alias() on (one per model class)


_SUBQUERY_TYPES = (QuerySet, Query, Subquery, OuterRef, ResolvedOuterRef)  # Exists is a Subquery
_LEAF_EXPRS = frozenset((Value, Col))  # no source expressions: skip the call


def _has_subquery(exprs):
    """Some expr in exprs is, or contains, a subquery (Subquery/Exists, a queryset used as an
    expression, an OuterRef). query_shape() never accepts one, so a chain annotated with it always
    ends up rebuilt the stock way: recording it lazily is wasted work. Walks source expressions
    and Q trees iteratively (it runs on every annotate); a container it doesn't know is reported
    as False, which only costs the lazy detour."""
    stack = list(exprs)
    while stack:
        expr = stack.pop()
        if isinstance(expr, _SUBQUERY_TYPES):
            return True
        if isinstance(expr, Q):
            for child in expr.children:
                stack.append(child[1] if isinstance(child, tuple) else child)  # noqa: PERF401 - a loop beats extend(genexpr) here
        elif isinstance(expr, Expression) and type(expr) not in _LEAF_EXPRS:
            stack.extend(expr.get_source_expressions())
    return False


def _lazy_annotate(qs, args, kwargs, select):
    stock = _STOCK_ANNOTATE if select else _STOCK_ALIAS
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if _has_subquery((*args, *kwargs.values())):
        return stock(qs._realize() if isinstance(qs, LazyQuerySet) else qs, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if (
            not getattr(qs, "_cloning_enabled", True)
            or qs._realized is not None
            or qs._lazy_base is None
        ):
            return stock(qs._realize(), *args, **kwargs)
        ops = qs._lazy_ops
        # annotate() after a slice wraps the limited query - realize.
        if _ops_sliced(ops):
            return stock(qs._realize(), *args, **kwargs)
        prior = tuple((a, e, op[2]) for op in ops if op[0] == "annotate" for a, _raw, e in op[1])
    else:
        if (
            not getattr(qs, "_cloning_enabled", True)
            or qs.query.is_sliced
            or (lazy_class := _lazy_class_for(qs)) is None
        ):
            return stock(qs, *args, **kwargs)
        ops = ()
        prior = ()
    # _annotate()'s call-time raises, in stock order.
    invalid = sorted(
        str(a) for a in args + tuple(kwargs.values()) if not hasattr(a, "resolve_expression")
    )
    if invalid:
        raise TypeError(f"QuerySet.annotate() received non-expression(s): {', '.join(invalid)}.")
    annotations = {}
    for arg in args:
        try:
            if arg.default_alias in kwargs:
                raise ValueError(
                    f"The named annotation '{arg.default_alias}' conflicts with the "
                    "default name for another annotation."
                )
        except (TypeError, AttributeError):
            raise TypeError("Complex annotations require an alias") from None
        annotations[arg.default_alias] = arg
    annotations.update(kwargs)
    # _annotate() checks conflicts against qs._fields when set - a values()
    # mask shrinks the namespace (annotate(num=...) after values('pk') is
    # legal because 'num' isn't selected).
    names = qs._fields if qs._fields is not None else _field_names(qs.model)
    for alias, annotation in annotations.items():
        if alias in names:
            raise ValueError(f"The annotation '{alias}' conflicts with a field on the model.")
        if isinstance(annotation, FilteredRelation):
            # Filtered-relation joins are their own bookkeeping - stock.
            target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
            return stock(target, *args, **kwargs)
    # check_alias()'s pattern rejection + % deprecation warning run per
    # call in stock - not memoizable.
    scratch = _SCRATCH_QUERIES.get(qs.model)
    if scratch is None:
        scratch = _SCRATCH_QUERIES[qs.model] = Query(qs.model)  # check_alias() reads no state
    for alias in annotations:
        scratch.check_alias(alias)
    resolved = _check_annotations(qs.model, prior, tuple(annotations.items()), select)
    op = (
        "annotate",
        tuple((alias, expr, resolved[alias]) for alias, expr in annotations.items()),
        select,
    )
    if isinstance(qs, LazyQuerySet):
        return type(qs)(qs._lazy_base, ops + (op,))
    return lazy_class(qs, (op,))


def mint_order_by(self, *field_names):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ORDER_BY, self, *field_names)
    if isinstance(self, LazyQuerySet):
        if not getattr(self, "_cloning_enabled", True):
            # Mutate self like stock's no-clone _chain().
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reorder a query once a slice has been taken.")
            self.query.clear_ordering(force=True, clear_default=False)
            self.query.add_ordering(*field_names)
            return self
        if self._realized is not None:
            return _STOCK_ORDER_BY(self._realize(), *field_names)
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reorder a query once a slice has been taken.")
        if _order_fields_lazy_ok(self, field_names):
            return type(self)(self._lazy_base, self._lazy_ops + (("order_by", tuple(field_names)),))
        return _STOCK_ORDER_BY(self._realize(), *field_names)
    if self.query.is_sliced:
        raise TypeError("Cannot reorder a query once a slice has been taken.")
    if (lazy_class := _lazy_class_for(self)) and _order_fields_lazy_ok(self, field_names):
        return lazy_class(self, (("order_by", tuple(field_names)),))
    return _STOCK_ORDER_BY(self, *field_names)


def _order_fields_lazy_ok(qs, field_names):
    """Strings that resolve to model fields - 'pk' included. Joins,
    transforms and expressions take the stock path, where ordering-invalid
    names raise the canonical FieldError."""
    for name in field_names:
        if not isinstance(name, str):
            return False
        bare = name.removeprefix("-")
        if bare == "?":
            continue
        parts = bare.split("__")
        try:
            field = qs.model._meta.pk if parts[0] == "pk" else qs.model._meta.get_field(parts[0])
        except Exception:  # noqa: BLE001 - unknown name: stock raises the FieldError
            return False
        if getattr(field, "is_relation", False) or len(parts) > 1:
            return False
    return True


def mint_select_related(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_SELECT_RELATED, self, *fields)
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.select_related(self, *fields)
    if not getattr(self, "_cloning_enabled", True):
        return _STOCK_SELECT_RELATED(self, *fields)
    if not fields:
        # Deprecated spelling: stock emits the warning at call time.
        return _STOCK_SELECT_RELATED(self, *fields)
    op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
    if (lazy_class := _lazy_class_for(self)) and not (
        getattr(self, "_fetch_mode", None) is not DEFAULT_FETCH_MODE
        and getattr(self._fetch_mode, "track_peers", False)
    ):
        # (FETCH_PEERS + select_related() reads go stock: recording them would be replayed.)
        return lazy_class(self, (op,))
    return _STOCK_SELECT_RELATED(self, *fields)


def mint_reverse(self):
    if MODE.depth:
        return _in_stock_mode(_STOCK_REVERSE, self)
    if isinstance(self, LazyQuerySet):
        if not getattr(self, "_cloning_enabled", True):
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reverse a query once a slice has been taken.")
            self.query.standard_ordering = not self.query.standard_ordering
            return self
        if self._realized is not None:
            return _STOCK_REVERSE(self._realize())
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reverse a query once a slice has been taken.")
        return type(self)(self._lazy_base, self._lazy_ops + (("reverse",),))
    if self.query.is_sliced:
        raise TypeError("Cannot reverse a query once a slice has been taken.")
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("reverse",),))
    return _STOCK_REVERSE(self)


def mint_distinct(self, *field_names):
    if MODE.depth:
        return _in_stock_mode(_STOCK_DISTINCT, self, *field_names)
    if field_names:
        return _STOCK_DISTINCT(self, *field_names)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or _ops_sliced(self._lazy_ops)
        ):
            return _STOCK_DISTINCT(self._realize() if self._realized is not None else self)
        return type(self)(self._lazy_base, self._lazy_ops + (("distinct",),))
    if self.query.is_sliced:
        return _STOCK_DISTINCT(self)
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("distinct",),))
    return _STOCK_DISTINCT(self)


def _deferral(self, kind, names, stock):
    """only()/defer() as a lazy op when the names are plain concrete fields and nothing else has
    deferred yet (a second only()/defer() merges with the first: stock's job)."""
    if not names or not all(_deferrable(self, kind, n) for n in names):
        return stock(self, *names)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or self._fields is not None
            or any(op[0] in ("only", "defer") for op in self._lazy_ops)
        ):
            return stock(self._realize() if self._realized is not None else self, *names)
        return type(self)(self._lazy_base, self._lazy_ops + ((kind, tuple(names)),))
    if (lazy_class := _lazy_class_for(self)) and self._fields is None:
        return lazy_class(self, ((kind, tuple(names)),))
    return stock(self, *names)


def _deferrable(qs, kind, name):
    if not isinstance(name, str) or LOOKUP_SEP in name:
        return False
    if name == "pk":
        return kind == "only"  # defer("pk") is stock's job
    try:
        field = qs.model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return bool(field.concrete) and not field.many_to_many and field.name == name


def mint_only(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ONLY, self, *fields)
    return _deferral(self, "only", fields, _STOCK_ONLY)


def mint_defer(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_DEFER, self, *fields)
    return _deferral(self, "defer", fields, _STOCK_DEFER)


def mint_prefetch_related(self, *lookups):
    """prefetch_related() never touches the Query - it only appends to the queryset's lookups,
    which run after the rows are fetched - so it is a lazy op the shape build ignores."""
    if MODE.depth:
        return _in_stock_mode(_STOCK_PREFETCH, self, *lookups)
    if lookups != (None,) and not (
        lookups and all(isinstance(n, (str, Prefetch)) for n in lookups)
    ):
        return _STOCK_PREFETCH(self, *lookups)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or self._fields is not None
        ):
            return _STOCK_PREFETCH(
                self._realize() if self._realized is not None else self, *lookups
            )
        return type(self)(self._lazy_base, self._lazy_ops + (("prefetch", lookups),))
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("prefetch", lookups),))
    return _STOCK_PREFETCH(self, *lookups)


def mint_getitem(self, k):
    if MODE.depth:
        return _in_stock_mode(_STOCK_GETITEM, self, k)
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.__getitem__(self, k)
    if not isinstance(k, (int, slice)) or self._result_cache is not None:
        return _STOCK_GETITEM(self, k)
    if (
        isinstance(k, slice)
        and k.step is None
        and (k.start is None or k.start >= 0)
        and (k.stop is None or k.stop >= 0)
        and (lazy_class := _lazy_class_for(self))
    ):
        return lazy_class(self, (("slice", k.start, k.stop),))
    return _STOCK_GETITEM(self, k)


def _lazy_get_clone(qs, args, kwargs):
    """filter(...).order_by()[:MAX_GET_RESULTS] as lazy ops, or None for stock's get().

    That is what QuerySet.get() builds (clear ordering, LIMIT 21), except that stock reaches
    for `clone.query` along the way and so realizes a full Query for every get(). Only chains
    the lazy layer already accepts qualify, and those can never have distinct fields, a
    combinator or select_for_update - the other branches of stock's get()."""
    if getattr(qs, "_defer_next_filter", False) or not getattr(qs, "_cloning_enabled", True):
        return None
    lazy_class = None
    if isinstance(qs, LazyQuerySet):
        if qs._realized is not None or _ops_sliced(qs._lazy_ops):
            return None
    elif (lazy_class := _lazy_class_for(qs)) is None:
        return None
    clone = _lazy_or_stock(qs, "filter", _STOCK_FILTER, args, kwargs, lazy_class)
    if not isinstance(clone, LazyQuerySet) or clone._realized is not None:
        return None
    # .order_by()[:MAX_GET_RESULTS] on the recorded chain, as one queryset: the same two ops
    # mint_order_by() (no fields always records) and __getitem__ append.
    return type(clone)(
        clone._lazy_base,
        clone._lazy_ops + (("order_by", ()), ("slice", None, MAX_GET_RESULTS)),
    )


def mint_get(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_GET, self, *args, **kwargs)
    clone = _lazy_get_clone(self, args, kwargs)
    if clone is None:
        return _STOCK_GET(self, *args, **kwargs)
    num = len(clone)
    if num == 1:
        return clone._result_cache[0]
    name = self.model._meta.object_name
    if not num:
        raise self.model.DoesNotExist(f"{name} matching query does not exist.")
    shown = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise self.model.MultipleObjectsReturned(
        f"get() returned more than one {name} -- it returned {shown}!"
    )


def mint_values(self, *fields, **expressions):
    if MODE.depth:
        return _in_stock_mode(_STOCK_VALUES, self, *fields, **expressions)
    if isinstance(self, LazyQuerySet):
        return self.values(*fields, **expressions)
    if expressions:
        return _stock_values_expressions(self, fields, expressions)
    if (lazy_class := _lazy_class_for(self)) is None:
        return _STOCK_VALUES(self, *fields)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES(self, *fields)
    lqs = lazy_class(self, (("values", fields),))
    lqs._fields = fields
    lqs._iterable_class = ValuesIterable
    return lqs


def mint_values_list(self, *fields, flat=False, named=False):
    if MODE.depth:
        return _in_stock_mode(_STOCK_VALUES_LIST, self, *fields, flat=flat, named=named)
    if flat and named:
        raise TypeError("'flat' and 'named' can't be used together.")
    if flat and len(fields) != 1:
        if len(fields) > 1:
            raise TypeError(
                "'flat' is not valid when values_list is called with more than one field."
            )
        # flat with no fields warns at call time and defaults to the first
        # concrete field - stock produces both the warning and the default.
        target = self._realize() if isinstance(self, LazyQuerySet) else self
        return _STOCK_VALUES_LIST(target, flat=flat)
    if isinstance(self, LazyQuerySet):
        return self.values_list(*fields, flat=flat, named=named)
    if named or any(hasattr(f, "resolve_expression") for f in fields):
        return _STOCK_VALUES_LIST(self, *fields, flat=flat, named=named)
    if (lazy_class := _lazy_class_for(self)) is None:
        return _STOCK_VALUES_LIST(self, *fields, flat=flat, named=named)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES_LIST(self, *fields, flat=flat)
    lqs = lazy_class(self, (("values_list", fields, flat, named),))
    lqs._fields = fields
    lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    return lqs
