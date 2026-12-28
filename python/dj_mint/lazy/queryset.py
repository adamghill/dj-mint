"""LazyQuerySet, which holds the recorded ops, and which querysets may become one."""

import threading
import warnings
from operator import attrgetter
from typing import Any, Generic

import django
from django.db import connections
from django.db.models.query import (
    REPR_OUTPUT_SIZE,
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from ..iterables import DEFAULT_FETCH_MODE
from ..mode import MODE
from ..shape import plain_compile
from .build import _UNSEEN
from .evaluate import _REALIZE, _lazy_iter, _lazy_rows, _lazy_single, _tracks_peers
from .resolve import _ops_sliced, _resolve_values_fields
from .stock import (
    _STOCK_ALIAS,
    _STOCK_ANNOTATE,
    _STOCK_DEFER,
    _STOCK_DISTINCT,
    _STOCK_EXCLUDE,
    _STOCK_FILTER,
    _STOCK_FIRST,
    _STOCK_GETITEM,
    _STOCK_LAST,
    _STOCK_ONLY,
    _STOCK_ORDER_BY,
    _STOCK_PREFETCH,
    _STOCK_REVERSE,
    _STOCK_SELECT_RELATED,
    _STOCK_VALUES,
    _STOCK_VALUES_LIST,
)

_SET_DICT = object.__setattr__
_FIRST_LAST_HONORS_NO_ORDERING = django.VERSION >= (6, 1)


# _lazy_class_for()'s checks as one C-level attrgetter + tuple compare: the pristine values a
# fresh QuerySet/Query carries. `==` against these is as strict as the truthiness tests it
# replaces or stricter ({} for select_related, [] for select): a stricter miss only means stock.
_QS_STATE = attrgetter(
    "_iterable_class",
    "_fields",
    "_result_cache",
    "_sticky_filter",
    "_defer_next_filter",
    "_prefetch_related_lookups",
)
_QS_PRISTINE = (ModelIterable, None, None, False, False, ())
_QUERY_STATE = attrgetter(
    "default_cols",
    "select",
    "group_by",
    "order_by",
    "low_mark",
    "high_mark",
    "distinct",
    "distinct_fields",
    "select_for_update",
    "select_related",
    "values_select",
    "selected",
    "annotations",
    "annotation_select_mask",
    "combinator",
    "extra",
    "extra_tables",
    "extra_order_by",
    "deferred_loading",
    "explain_info",
    "default_ordering",
    "standard_ordering",
    "_filtered_relations",
)
_QUERY_PRISTINE = (
    True,
    (),
    None,
    (),
    0,
    None,
    False,
    (),
    False,
    False,
    (),
    None,
    {},
    None,
    None,
    {},
    (),
    (),
    (frozenset(), True),
    None,
    True,
    True,
    {},
)


def _lazy_class_for(qs):
    """The LazyQuerySet class that can record on the plain queryset `qs`, or None for stock.

    The lazy cache key encodes only model + recorded ops - state already on
    qs (a where clause, annotations, values(), prefetch, a combinator,
    slicing, ...) is invisible to it and would collide with a pristine base
    producing different SQL. Anything but the QuerySet/Query defaults goes
    stock."""
    if _QS_STATE(qs) != _QS_PRISTINE or not getattr(qs, "_cloning_enabled", True):
        return None
    q = qs.query
    where = q.where
    if not (
        type(q) is Query  # a project's own can filter or compile differently
        and type(where) is WhereNode
        and not where.children
        and not where.negated
        and _QUERY_STATE(q) == _QUERY_PRISTINE
    ):
        return None
    cls = type(qs)
    return LazyQuerySet if cls is QuerySet else _custom_lazy_class(cls)


# What a QuerySet subclass may define and still be recorded, besides names QuerySet doesn't have.
# The lazy layer takes shortcuts past the other methods (get() doesn't call filter(), a recorded
# op doesn't call _clone()), so a class that overrides one of those runs stock. It never takes a
# shortcut past these: it calls _fetch_all() where stock does, and leaves writes to the caller.
_OVERRIDABLE = frozenset(
    {
        "_fetch_all",
        "as_manager",
        *(
            prefix + name
            for prefix in ("", "a")
            for name in (
                "bulk_create",
                "bulk_update",
                "create",
                "delete",
                "get_or_create",
                "update",
                "update_or_create",
            )
        ),
    }
)
# What Python itself puts in a class's __dict__, and typing's subscript hook.
_CLASS_METADATA = frozenset(
    {
        "__annotate__",
        "__annotate_func__",
        "__annotations__",
        "__annotations_cache__",
        "__class_getitem__",
        "__dict__",
        "__doc__",
        "__firstlineno__",
        "__module__",
        "__orig_bases__",
        "__parameters__",
        "__qualname__",
        "__static_attributes__",
        "__type_params__",
        "__weakref__",
    }
)
_CUSTOM_LAZY = "_dj_mint_lazy_class"  # (class or None, class dicts looked at, their total length)


def _custom_lazy_class(cls):
    """The LazyQuerySet subclass for a project's own QuerySet class, or None if it needs stock.

    Kept in the class's own __dict__, so it's freed with the class. The dicts' total length is
    checked on every use: a method patched onto the class later (mock.patch.object) adds a name."""
    cached = cls.__dict__.get(_CUSTOM_LAZY)
    if cached is not None and sum(map(len, cached[1])) == cached[2]:
        return cached[0]
    custom = [c for c in cls.__mro__ if c not in QuerySet.__mro__ and c is not Generic]
    lazy_class = None
    if type(cls) is type and all(_recordable(name) for c in custom for name in c.__dict__):
        # (cls, LazyQuerySet): the project's methods run first and super() reaches the lazy layer,
        # exactly where it reaches QuerySet in stock.
        lazy_class = type(
            cls.__name__,
            (cls, LazyQuerySet),
            {
                "__module__": cls.__module__,
                "__qualname__": cls.__qualname__,
                "__doc__": cls.__doc__,
                "_lazy_stock_class": cls,
                # `self.__class__(...)` in a project's method builds its own class, as in stock.
                "__class__": property(lambda self: cls),
            },
        )
    dicts = tuple(c.__dict__ for c in custom)
    setattr(cls, _CUSTOM_LAZY, None)  # counted below
    setattr(cls, _CUSTOM_LAZY, (lazy_class, dicts, sum(map(len, dicts))))
    return lazy_class


def _recordable(name):
    if name in _OVERRIDABLE or name in _CLASS_METADATA:
        return True
    if name.startswith("__") and name.endswith("__"):
        return False
    return not (hasattr(LazyQuerySet, name) or name in _LAZY_STATE or name.startswith("_lazy_"))


def _realized_call(name, sync=()):
    """A LazyQuerySet method that hands the call to the realized queryset in one step.

    Inherited, `QuerySet.update()` (say) runs against the LazyQuerySet: every `self.query`,
    `self._chain()` and attribute write goes through the lazy indirection on its way to the
    real queryset, which made chains ending in a write slower than stock. `sync` names the
    attributes stock sets on `self` (update() sets _for_write, clears _result_cache) - copied
    back so the lazy queryset is left exactly as stock leaves its own.
    """

    def method(self, *args, **kwargs):
        target = self._realize()
        result = getattr(QuerySet, name)(target, *args, **kwargs)
        for attr in sync:
            object.__setattr__(self, attr, getattr(target, attr))
        return result

    method.__name__ = name
    method.__qualname__ = f"LazyQuerySet.{name}"
    method.__doc__ = getattr(QuerySet, name).__doc__
    return method


class LazyQuerySet(QuerySet):
    """A QuerySet that records whitelisted ops instead of building a Query.

    Constructed either lazily (base queryset + op tuple) or clone-style
    (model=/query=/using=/hints= kwargs, e.g. deepcopy()), in which case it
    materializes immediately. Every method not overridden here works because
    .query and _chain()/_clone() materialize transparently.
    """

    _iterable_class: Any  # ModelIterable / ValuesIterable / (Flat)ValuesListIterable
    _lazy_stock_class = QuerySet  # what stock's queryset would be (see _custom_lazy_class)

    def __init__(self, base=None, ops=(), model=None, query=None, using=None, hints=None):
        if base is None or not ops or type(ops) is not tuple:
            # Clone-style construction: stand up a fully materialized qs. A project's method may
            # do it too, as `type(self)(self.model, self.query, ...)`: stock's positional order.
            if base is not None:
                using = using if model is None else model
                hints = hints if query is None else query
                model, query = base, ops or None
            self._lazy_base = None
            self._lazy_ops = ()
            self._lazy_built = None
            self._lazy_query = query
            self._realized = (
                self._lazy_stock_class(model=model, query=query, using=using, hints=hints)
                if model is not None
                else None
            )
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._result_cache: list | None = None
            self._sticky_filter = False
            self._for_write = False
            self._cloning_enabled = True
            self._prefetch_related_lookups: tuple = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._fetch_mode = DEFAULT_FETCH_MODE
            self._defer_next_filter = False
            return
        # One __dict__ write instead of ~20 setattr calls: this class overrides __setattr__
        # (to forward writes to a realized qs), and nothing is realized yet at construction.
        fields = getattr(base, "_fields", None)
        iterable_class = base._iterable_class
        # values()/values_list() ops determine the iterable class; the chain
        # always builds on _lazy_base (the pristine qs), so derive from ops.
        prefetch: tuple = ()
        for op in ops:
            if op[0] == "prefetch":
                prefetch = () if op[1] == (None,) else prefetch + op[1]
            elif op[0] == "values":
                fields = op[1]
                iterable_class = ValuesIterable
            elif op[0] == "values_list":
                fields = op[1]
                iterable_class = FlatValuesListIterable if op[2] else ValuesListIterable
        # A fresh instance's __dict__ is empty: replace it outright (object.__setattr__ skips
        # the override).
        _SET_DICT(
            self,
            "__dict__",
            {
                "_lazy_base": base,
                "_lazy_ops": ops,
                "_lazy_built": None,
                "_lazy_query": None,
                "_realized": None,
                "model": base.model,
                "_db": base._db,
                "_hints": base._hints,
                "_result_cache": None,
                "_sticky_filter": getattr(base, "_sticky_filter", False),
                "_for_write": base._for_write,
                "_cloning_enabled": getattr(base, "_cloning_enabled", True),
                "_defer_next_filter": getattr(base, "_defer_next_filter", False),
                "_prefetch_related_lookups": prefetch,
                "_prefetch_done": False,
                "_known_related_objects": getattr(base, "_known_related_objects", {}),
                "_iterable_class": iterable_class,
                "_fields": fields,
                "_fetch_mode": getattr(base, "_fetch_mode", None),
            },
        )

    # Query-set state _realize() copies onto the realized qs. If the realize
    # already happened (stock internals chain through clone.query.set_values,
    # then assign clone._iterable_class), writes must propagate or the
    # realized qs keeps a stale iterable/mask pair.
    _REALIZED_ATTRS = frozenset(
        {
            "_fields",
            "_fetch_mode",
            "_known_related_objects",
            "_prefetch_related_lookups",
            "_for_write",
            "_db",
            "_hints",
            "_iterable_class",
            "_sticky_filter",
            "_defer_next_filter",
            "_result_cache",
            "_prefetch_done",
        }
    )

    def __setattr__(self, name, value):
        realized = self.__dict__.get("_realized")
        if realized is not None and name in LazyQuerySet._REALIZED_ATTRS:
            setattr(realized, name, value)
        super().__setattr__(name, value)
        if realized is not None and name not in _LAZY_STATE and name in self.__dict__:
            realized.__dict__[name] = value  # an attribute of the project's own

    @property
    def query(self):
        if self._lazy_query is None:
            self._lazy_query = self._realize().query
            if self._result_cache is not None and all(
                self._lazy_query.alias_refcount[a] == 0 for a in self._lazy_query.alias_map
            ):
                # The lazy eval skipped compiling entirely; mint's hit path
                # leaves the same bookkeeping as_sql() would (shaped_compile
                # replays get_initial_alias() identically).
                self._lazy_query.get_initial_alias()
        return self._lazy_query

    @query.setter
    def query(self, q):
        self._lazy_query = q
        if self._realized is not None:
            self._realized.query = q

    def _realize(self):
        """Replay the recorded ops onto a real queryset."""
        if self._realized is None:
            if self._lazy_base is None:
                self._realized = self._lazy_stock_class(
                    model=self.model, query=self._lazy_query, using=self._db
                )
                return self._realized
            qs = self._lazy_base
            for op in self._lazy_ops:
                kind = op[0]
                if kind == "filter":
                    qs = _STOCK_FILTER(qs, *op[1], **op[2])
                elif kind == "exclude":
                    qs = _STOCK_EXCLUDE(qs, *op[1], **op[2])
                elif kind == "order_by":
                    qs = _STOCK_ORDER_BY(qs, *op[1])
                elif kind == "slice":
                    qs = _STOCK_GETITEM(qs, slice(op[1], op[2]))
                elif kind == "reverse":
                    qs = _STOCK_REVERSE(qs)
                elif kind == "distinct":
                    qs = _STOCK_DISTINCT(qs)
                elif kind == "prefetch":
                    qs = _STOCK_PREFETCH(qs, *op[1])
                elif kind == "only":
                    qs = _STOCK_ONLY(qs, *op[1])
                elif kind == "defer":
                    qs = _STOCK_DEFER(qs, *op[1])
                elif kind == "values":
                    qs = _STOCK_VALUES(qs, *op[1])
                elif kind == "values_list":
                    qs = _STOCK_VALUES_LIST(qs, *op[1], flat=op[2], named=op[3])
                elif kind == "select_related":
                    qs = _STOCK_SELECT_RELATED(qs, *op[1])
                elif kind == "sr_clear":
                    qs = _STOCK_SELECT_RELATED(qs, None)
                elif kind == "annotate":
                    # The record path already ran check_alias()/add_annotation
                    # validation (and emitted its warnings) on a scratch
                    # query; replaying onto the real qs mustn't re-warn.
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        for alias, raw, resolved in op[1]:
                            try:
                                qs = (_STOCK_ANNOTATE if op[2] else _STOCK_ALIAS)(
                                    qs, **{alias: raw}
                                )
                            except Exception:  # noqa: BLE001 - see below
                                # Raw F() refs consumed call-time state
                                # (register_lookup contexts, ...) - replay the
                                # record-time resolved expr instead.
                                qs = (_STOCK_ANNOTATE if op[2] else _STOCK_ALIAS)(
                                    qs, **{alias: resolved}
                                )
            # State mutated on this lazy qs itself (e.g. related descriptors
            # assign qs._fetch_mode after get_queryset()) must survive into
            # the realized chain the same way _clone() copies it forward.
            qs._fetch_mode = self._fetch_mode
            qs._known_related_objects = self._known_related_objects
            qs._prefetch_related_lookups = self._prefetch_related_lookups
            qs._fields = self._fields
            qs._for_write = self._for_write
            qs._db = self._db
            qs._hints = self._hints
            qs._iterable_class = self._iterable_class
            qs._sticky_filter = self._sticky_filter
            qs._defer_next_filter = self._defer_next_filter
            if len(self.__dict__) > len(_LAZY_STATE):
                # Attributes a project put on this queryset: its iterable class may read them.
                for name in self.__dict__.keys() - _LAZY_STATE:
                    qs.__dict__[name] = self.__dict__[name]
            self._realized = qs
        return self._realized

    def _chain(self):
        return self._realize()._chain()

    def _clone(self):
        return self._realize()._clone()

    def __getattr__(self, name):
        # Forward anything not defined on LazyQuerySet itself (e.g. methods
        # on a custom QuerySet subclass the base was built from) to the
        # realized queryset. Guard our own internals so attribute probing
        # before __init__ completes can't recurse into _realize().
        if name.startswith("_lazy_") or name == "_realized":
            raise AttributeError(name)
        return getattr(self._realize(), name)

    @property
    def ordered(self):
        """query.ordered without materializing: order_by() ops replace, and
        an empty order_by() drops default ordering (else Meta.ordering
        decides)."""
        if self._realized is not None:
            return self._realized.ordered
        order_by = ()
        default_ordering = True
        # An aggregate annotation sets query.group_by, which cancels default
        # ordering's guarantee in QuerySet.ordered.
        has_group_by = False
        for op in self._lazy_ops:
            if op[0] == "order_by":
                order_by = op[1]
                if not op[1]:
                    default_ordering = False
            elif op[0] == "annotate" and not has_group_by:
                has_group_by = any(getattr(e, "contains_aggregate", False) for _a, _r, e in op[1])
        model = self.model
        assert model is not None  # a lazily built queryset always has its model
        return bool(order_by or (default_ordering and not has_group_by and model._meta.ordering))

    def _fetch_all(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is None:
            # Once materialized (or externally mutated through .query), the
            # realized queryset is authoritative.
            db = None
            if self._realized is not None:
                rows: Any = _REALIZE
            else:
                db = self.db  # the one router call: qs.db is a property that asks it
                rows = _lazy_rows(self, db)
            if rows is _REALIZE or rows is _UNSEEN:
                qs = self._realize()
                # A chain the lazy path gave back already asked the router: pin its answer for
                # the stock fetch, as _realize_pinned() does for count()/exists().
                pinned = db is not None and qs._db is None
                if pinned:
                    qs._db = db
                try:
                    if rows is _UNSEEN:
                        with plain_compile():
                            QuerySet._fetch_all(qs)
                    else:
                        QuerySet._fetch_all(qs)  # not qs's own override: that is what called us
                finally:
                    if pinned:
                        qs._db = None
                self.__dict__.update(qs.__dict__)
                self._lazy_query = qs.query
            else:
                self._result_cache = rows
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()

    def iterator(self, chunk_size=None):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if chunk_size is None:
            if self._prefetch_related_lookups:
                raise ValueError(
                    "chunk_size must be provided when using QuerySet.iterator() after "
                    "prefetch_related()."
                )
        elif chunk_size <= 0:
            raise ValueError("Chunk size must be strictly positive.")
        db = self.db
        use_chunked_fetch = not connections[db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
        if self._realized is None and use_chunked_fetch and not self._prefetch_related_lookups:
            # QuerySet._iterator()'s iterable fetches `chunk_size or 2000` rows at a time.
            it = _lazy_iter(self, db, chunk_size or 2000)
            if it is not None:
                return it
        # The rest of stock's iterator(): its own router call is the one just made above.
        return self._realize()._iterator(use_chunked_fetch, chunk_size)

    def count(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is not None:
            return len(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "count")
        return self._realized.count()

    def exists(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is not None:
            return bool(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "exists")
        return self._realized.exists()

    def values(self, *fields, **expressions):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._realized is not None:
            return _STOCK_VALUES(self._realize(), *fields, **expressions)
        if not self._cloning_enabled:
            target = self._realize()
            return _STOCK_VALUES(target, *fields, **expressions)
        if expressions:
            # values(**expr) annotates - out of lazy scope.
            return _stock_values_expressions(self._realize(), fields, expressions)
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES(self._realize(), *fields)
        if self._prefetch_related_lookups:
            return _STOCK_VALUES(self._realize(), *fields)
        lqs = type(self)(self._lazy_base, self._lazy_ops + (("values", fields),))
        lqs._fields = fields
        lqs._iterable_class = ValuesIterable
        return lqs

    def values_list(self, *fields, flat=False, named=False):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if flat and named:
            raise TypeError("'flat' and 'named' can't be used together.")
        if flat and len(fields) != 1:
            if len(fields) > 1:
                raise TypeError(
                    "'flat' is not valid when values_list is called with more than one field."
                )
            # flat with no fields warns at call time and defaults to the
            # first concrete field - let stock produce both.
            return _STOCK_VALUES_LIST(self._realize(), flat=flat)
        if self._realized is not None:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        if not self._cloning_enabled:
            target = self._realize()
            return _STOCK_VALUES_LIST(target, *fields, flat=flat, named=named)
        if named or any(hasattr(f, "resolve_expression") for f in fields):
            # NamedValuesListIterable / expression fields: not mint iterables.
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat)
        if self._prefetch_related_lookups:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        lqs = type(self)(self._lazy_base, self._lazy_ops + (("values_list", fields, flat, named),))
        lqs._fields = fields
        lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
        return lqs

    def select_related(self, *fields):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        # select_related() is allowed after slicing (unlike filter/order_by).
        if not self._cloning_enabled:
            q = self.query
            if fields == (None,):
                q.select_related = False
            elif fields:
                q.add_select_related(*fields)
            else:
                q.select_related = True
            return self
        if not fields:
            # select_related() with no args is deprecated and must warn at
            # call time - realize and let stock emit it.
            return self._realize().select_related(*fields)
        if self._realized is not None or (
            self._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(self)
        ):
            # FETCH_PEERS + select_related() reads go stock: no point recording them.
            return self._realize().select_related(*fields)
        op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
        return type(self)(self._lazy_base, self._lazy_ops + (op,))

    # Writes (always stock: see mode.py) and terminals the lazy layer never serves.
    update = _realized_call("update", sync=("_for_write", "_result_cache"))
    _update = _realized_call("_update", sync=("_result_cache",))
    delete = _realized_call("delete", sync=("_result_cache",))
    _raw_delete = _realized_call("_raw_delete")
    select_for_update = _realized_call("select_for_update")
    aggregate = _realized_call("aggregate")
    union = _realized_call("union")
    intersection = _realized_call("intersection")
    difference = _realized_call("difference")
    extra = _realized_call("extra")

    def all(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._realized is None:
            return type(self)(self._lazy_base, self._lazy_ops)
        return self._realized.all()

    def _first_last_target(self):
        """The queryset first()/last() slice, or None to leave the call to stock.

        Mirrors QuerySet.first(): `self` when it is ordered (or default ordering was switched
        off), else self ordered by pk - decided from the recorded ops, without realizing a
        Query. Anything that needs the real query (realized, sliced, cloning disabled, an
        annotation that may add GROUP BY and so needs Django's aggregation check) is stock's."""
        if (
            self._realized is not None
            or not self._cloning_enabled
            or self._defer_next_filter
            or _ops_sliced(self._lazy_ops)
        ):
            return None
        if self.ordered:
            return self, True
        # Django 6.1 added `or not self.query.default_ordering` to first()/last(): an explicit
        # order_by() (no ordering at all) is honoured instead of forcing pk ordering.
        if _FIRST_LAST_HONORS_NO_ORDERING and any(
            op[0] == "order_by" and not op[1] for op in self._lazy_ops
        ):
            return self, True
        if any(op[0] == "annotate" for op in self._lazy_ops):
            return None
        return self, False

    def first(self):
        """Return the first object of a query or None if no match is found."""
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        target = self._first_last_target()
        if target is None:
            return _STOCK_FIRST(self)
        queryset = self if target[1] else self.order_by("pk")
        for obj in queryset[:1]:
            return obj

    def last(self):
        """Return the last object of a query or None if no match is found."""
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        target = self._first_last_target()
        if target is None:
            return _STOCK_LAST(self)
        queryset = self.reverse() if target[1] else self.order_by("-pk")
        for obj in queryset[:1]:
            return obj

    def __getitem__(self, k):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if not isinstance(k, (int, slice)):
            raise TypeError(f"QuerySet indices must be integers or slices, not {type(k).__name__}.")
        if (isinstance(k, int) and k < 0) or (
            isinstance(k, slice)
            and ((k.start is not None and k.start < 0) or (k.stop is not None and k.stop < 0))
        ):
            raise ValueError("Negative indexing is not supported.")
        if self._result_cache is not None:
            return self._result_cache[k]
        if self._realized is not None:
            return self._realized[k]
        if isinstance(k, slice) and k.step is None:
            return type(self)(self._lazy_base, self._lazy_ops + (("slice", k.start, k.stop),))
        return self._realize()[k]

    def __repr__(self):
        # Stock semantics: slice self (hits _result_cache when evaluated) and
        # report the wrapped queryset's class name.
        data = list(self[: REPR_OUTPUT_SIZE + 1])
        if len(data) > REPR_OUTPUT_SIZE:
            data[-1] = "...(remaining elements truncated)..."
        cls = self._lazy_base if self._lazy_base is not None else self._realize()
        return f"<{cls.__class__.__name__} {data!r}>"

    def __reduce__(self):
        return self._realize().__reduce__()

    def __deepcopy__(self, memo):
        return self._realize().__deepcopy__(memo)


# The instance attributes every LazyQuerySet has; any other was put there by a project.
_LAZY_STATE = frozenset(LazyQuerySet().__dict__)


# Stock values(**expressions) calls self.annotate(**expressions) internally. Left alone, that
# lands in our patched annotate: it records a lazy annotate op, keys the expressions, and then
# stock's `.query` access realizes it straight away - all wasted, and the result is the same
# stock queryset. This flag makes that one nested annotate go straight to stock.
_NESTED = threading.local()


def _stock_values_expressions(target, fields, expressions):
    _NESTED.stock_annotate = True
    try:
        return _STOCK_VALUES(target, *fields, **expressions)
    finally:
        _NESTED.stock_annotate = False
