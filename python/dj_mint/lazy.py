"""Deferred queryset construction (djox-style op notes).

Whitelisted queryset methods - filter()/exclude() with direct-value kwargs,
order_by() with strings, reverse(), and [a:b] slices - don't build a Query.
They record an op on a LazyQuerySet, a real QuerySet subclass whose .query
property replays the ops onto a real queryset on first touch, so any
non-whitelisted method (annotate, values, prefetch, ...) gets exact stock
semantics transparently.

The whitelisted evals (_fetch_all/list(), iterator(), count(), exists())
translate the ops into _query_shape()'s format and share _SHAPE_CACHE with
the compiled path: on a hit no Query is materialized at all. Where params
come from re-instantiated lookup objects (field.get_col() + get_lookup())
driven through the same process_rhs() calls as_sql() makes.

Safety: per lazy shape, the first eval replays the ops onto a real queryset,
verifies lazy_shape == _query_shape(realized.query) AND that lazily-derived
params same_values() the real compiled params; either mismatch marks the
lazy key LEFT_TO_DJANGO and every later eval materializes. SQL always comes
from Django's own as_sql() on the miss.
"""

import copy

from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import Field, Model, Q
from django.db.models.expressions import Expression, Value
from django.db.models.lookups import In, IsNull
from django.db.models.query import (
    GET_ITERATOR_CHUNK_SIZE,
    REPR_OUTPUT_SIZE,
    ModelIterable,
    QuerySet,
)
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from ._djmint import fetch_hydrate, hydrate_iter
from .compiler import (
    _LEFT_TO_DJANGO,
    _MAX_SHAPES,
    _QS_CAPTURE,
    _SHAPE_CACHE,
    _UNEXTRACTABLE,
    _leaf_sig,
    _query_shape,
    _shape_matches_nothing,
    execute_native,
    same_values,
)
from .eligibility import fetch_mode
from .iterables import (
    _STOCK_COUNT,
    _STOCK_EXISTS,
    MintModelIterable,
    _fetch_one,
    _model_plan,
    _prefix_params,
)

_STOCK_FILTER = QuerySet.filter
_STOCK_EXCLUDE = QuerySet.exclude
_STOCK_ORDER_BY = QuerySet.order_by
_STOCK_REVERSE = QuerySet.reverse
_STOCK_GETITEM = QuerySet.__getitem__

# Value types that can't be a lookup's "direct value" rhs - they compile to
# expressions or subqueries whose params aren't extractable lazily.
_DIRECT_RHS_REJECT = (Expression, QuerySet, Query)

_REALIZE = object()
_NO_SHAPE = object()

# Lazy shapes proven divergent from the real query's shape (or whose lazy
# params didn't match): never retried. Separate from _SHAPE_CACHE so lazy
# bookkeeping can't masquerade as cached SQL and the cache stays shareable.
_LAZY_LEFT = set()


def _forget_lazy_shapes(**_details):
    _LAZY_LEFT.clear()


from django.core.signals import setting_changed  # noqa: E402

setting_changed.connect(_forget_lazy_shapes)


def _resolve_leaf(model, name, value):
    """(lookup_cls, col, value) for the Lookup add_q() would build for
    `name=value`, or None when the kwarg is outside the lazy whitelist -
    joins, transforms, expression rhs, unresolvable names (stock then runs
    and raises or handles it canonically).

    A recipe, not the instance itself: process_rhs() can mutate leaf.rhs
    (UUID lookups re-wrap it in Replace() on every call), so each consumer
    re-instantiates the leaf rather than reuse one."""
    parts = name.split("__")
    if len(parts) > 2:
        return None
    field_name = parts[0]
    lookup_name = parts[1] if len(parts) == 2 else "exact"
    try:
        # get_field() resolves attnames too (author_id -> the author FK).
        field = (
            model._meta.pk
            if field_name == "pk"
            else model._meta.get_field(field_name)
        )
    except Exception:
        return None  # stock raises the canonical FieldError
    if not isinstance(field, Field):
        # get_field() also returns reverse relations (ManyToOneRel &
        # friends): no base-table lhs - always stock.
        return None
    # A relational field isn't rejected outright: author_id=1, author=1 and
    # author__in=[...] emit WHERE "book"."author_id" ... without a join.
    # Leafs whose lhs lands on a joined table are filtered by _leaf_sig().
    try:
        if len(parts) == 2:
            if field.get_transform(lookup_name) is not None:
                return None  # __year etc. produce a transform lhs, not a Col
            lookup_cls = field.get_lookup(lookup_name)
            if lookup_cls is None:
                return None
        else:
            lookup_cls = field.get_lookup("exact")
            if lookup_cls is None:
                return None
    except Exception:
        return None
    if not isinstance(lookup_cls, type):
        return None  # get_lookup() may hand back a function on custom fields
    if isinstance(value, _DIRECT_RHS_REJECT):
        return None
    if issubclass(lookup_cls, In) and not isinstance(value, (list, tuple)):
        try:
            # Iterators/generators are single-use; both the shape signature
            # and process_rhs() iterate the rhs, so materialize once.
            value = list(value)
        except TypeError:
            return None
    if field.is_relation:
        # check_related_objects(): model instances must be instances of the
        # field's related model - mismatches are stock's ValueError.
        related = field.related_model
        vals = value if isinstance(value, (list, tuple)) else (value,)
        for v in vals:
            if isinstance(v, Model) and not isinstance(v, related):
                return None
    # _get_col() builds leaf lhs as target.get_col(alias, final_field) - the
    # explicit output_field matters for relations (RelatedExact's prep reads
    # lhs.output_field.path_infos; output_field must be the FK itself).
    col = field.get_col(model._meta.db_table, field)
    try:
        leaf = lookup_cls(col, value)
    except Exception:
        return None
    if leaf.rhs is None and not leaf.can_use_none_as_rhs:
        # build_lookup()'s exact/iexact=None -> IsNull rewrite, decided by
        # the constructed leaf's rhs (a JSONField keeps None as JSON null;
        # Value() rhs and other prep'd Nones leave rhs non-None too).
        if lookup_name not in ("exact", "iexact"):
            return None  # stock raises ValueError - let it
        lookup_cls = field.get_lookup("isnull")
        if not isinstance(lookup_cls, type):
            return None
        leaf = lookup_cls(col, True)
        return (lookup_cls, col, True)
    if not leaf.rhs_is_direct_value():
        return None
    return (lookup_cls, col, value)


def _resolve_specs(model, kwargs):
    """(specs, kwargs) - [(lookup_cls, col, value), ...] in Q's sorted-kwargs
    order, plus kwargs with any single-use iterables materialized for the
    replay path - or None to fall back to stock."""
    specs = []
    norm = None
    for name, value in sorted(kwargs.items()):
        spec = _resolve_leaf(model, name, value)
        if spec is None:
            return None
        specs.append(spec)
        if spec[2] is not value and issubclass(spec[0], In):
            # __in replay needs the materialized list, not the exhausted
            # generator. Other transforms (None -> IsNull(col, True)) are
            # leaf-internal; stock redoes them on replay.
            norm = norm or dict(kwargs)
            norm[name] = spec[2]
    return specs, (norm if norm is not None else dict(kwargs))


def _apply_limits(low, high, start, stop):
    """Query.set_limits()'s accumulate-and-clamp semantics."""
    if stop is not None:
        high = min(high, low + stop) if high is not None else low + stop
    if start is not None:
        low = min(low + start, high) if high is not None else low + start
    return low, high


def _ops_sliced(ops):
    """is_sliced over the recorded slice ops."""
    low, high = 0, None
    for op in ops:
        if op[0] == "slice":
            low, high = _apply_limits(low, high, op[1], op[2])
    return low != 0 or high is not None


def _base_is_clean(qs):
    """Whether a plain queryset is a valid lazy-chain base.

    The lazy cache key encodes only model + recorded ops - state already on
    qs (a where clause, annotations, values(), prefetch, a combinator,
    slicing, ...) is invisible to it and would collide with a pristine base
    producing different SQL. Anything but the QuerySet/Query defaults goes
    stock."""
    if (
        type(qs) is not QuerySet
        or qs._iterable_class is not ModelIterable
        or qs._fields is not None
        or qs._result_cache is not None
        or qs._sticky_filter
        or qs._defer_next_filter
        or qs._prefetch_related_lookups
        or not getattr(qs, "_cloning_enabled", True)
    ):
        return False
    q = qs.query
    return (
        type(q.where) is WhereNode
        and not q.where.children
        and not q.where.negated
        and q.default_cols
        and not q.select
        and q.group_by is None
        and not q.order_by
        and q.low_mark == 0
        and q.high_mark is None
        and not q.distinct
        and not q.distinct_fields
        and not q.select_for_update
        and not q.select_related
        and not q.values_select
        and q.selected is None
        and not q.annotations
        and q.annotation_select_mask is None
        and q.combinator is None
        and not q.extra
        and not q.extra_tables
        and not q.extra_order_by
        and q.deferred_loading == (frozenset(), True)
        and q.explain_info is None
        and q.default_ordering
        and q.standard_ordering
        and not q._filtered_relations
    )


def _lazy_build(lqs, connection):
    """(shape, leaf_specs) for the recorded ops, or _NO_SHAPE.

    shape is in _query_shape()'s exact format so the miss path can verify
    equality against the realized query's shape."""
    base = lqs.model._meta.db_table
    children = []
    leafs = []
    order_by = ()
    default_ordering = True
    standard_ordering = True
    low, high = 0, None
    joins = []
    for op in lqs._lazy_ops:
        kind = op[0]
        if kind == "filter" or kind == "exclude":
            specs = op[3]
            sigs = []
            for lookup_cls, col, value in specs:
                leaf = lookup_cls(col, value)
                sig = _leaf_sig(leaf, base, connection)
                if sig is None:
                    return _NO_SHAPE
                sigs.append(sig)
                target = getattr(leaf.lhs, "target", None)
                if getattr(target, "is_relation", False):
                    # setup_joins() bookkeeps the related table even when no
                    # JOIN is emitted (author_id=1) - _lookup_joins parity.
                    joins.append(target.related_model._meta.db_table)
            if kind == "exclude":
                children.append(("AND", True, tuple(sigs)))
            else:
                children.extend(sigs)
            leafs.extend(specs)
        elif kind == "order_by":
            order_by = op[1]
            # add_ordering() only touches default_ordering when called empty.
            if not op[1]:
                default_ordering = False
        elif kind == "reverse":
            standard_ordering = not standard_ordering
        elif kind == "slice":
            low, high = _apply_limits(low, high, op[1], op[2])
    used = frozenset({base}) if leafs else frozenset()
    # _lookup_joins lists the base table only once a lookup ran, plus each
    # leaf's related table, deduplicated.
    joined = tuple(dict.fromkeys((base, *joins))) if leafs else ()
    shape = (
        True,  # default_cols
        (),  # values_select
        None,  # selected
        (frozenset(), True),  # deferred_loading
        joined,  # _lookup_joins
        used,  # used_aliases
        frozenset(),  # external_aliases
        ("AND", False, tuple(children)),
        order_by,
        tuple(getattr(lqs.model._meta, "ordering", None) or ()),
        default_ordering,
        standard_ordering,
        low,
        high,
    )
    return shape, tuple(leafs)


def _lazy_params(leaf_specs, compiler, connection):
    """_extract_params() over freshly re-instantiated leaf objects - a leaf
    must not be re-processed (process_rhs() can mutate rhs, e.g. UUID
    lookups wrap it in another Replace() every call)."""
    compiler = copy.copy(compiler)
    compiler.connection = connection
    params = []
    for lookup_cls, col, value in leaf_specs:
        if issubclass(lookup_cls, IsNull):
            continue
        _, ps = lookup_cls(col, value).process_rhs(compiler, connection)
        params.extend(ps)
    return params


def _lazy_fill(lqs, key, lazy_shape, leafs, connection):
    """Shape-miss path: replay the ops onto a real queryset, verify the lazy
    key reproduces _query_shape() and lazy params reproduce as_sql()'s
    params, then store Django's own (sql, spec, plan, compiler)."""
    qs = lqs._realize()
    real_shape = _query_shape(qs.query, connection)
    if real_shape is None or real_shape != lazy_shape:
        _LAZY_LEFT.add(key)
        return None
    it = MintModelIterable(qs)
    planned = _model_plan(it)
    if isinstance(planned, str):
        return None
    if planned is None:
        # Provably-empty shapes can cache the empty answer; value-dependent
        # empties (in=[]) cannot.
        if _shape_matches_nothing(lazy_shape):
            _SHAPE_CACHE[key] = (None, None, None, None)
        return None
    spec, plan, compiler, compiled = planned
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        params = _UNEXTRACTABLE
    if params is _UNEXTRACTABLE or not same_values(list(compiled[1]), params):
        _LAZY_LEFT.add(key)
        return None
    if len(_SHAPE_CACHE) >= _MAX_SHAPES:
        _SHAPE_CACHE.clear()
        _LAZY_LEFT.clear()
    entry = (compiled[0], spec, plan, compiler)
    _SHAPE_CACHE[key] = entry
    return entry


def _lazy_entry(lqs, db):
    """(shape, leaf_specs, entry, connection) from the lazy cache, or _REALIZE
    to materialize. entry = (sql, spec, plan, compiler); sql is None when the
    shape can provably match nothing. `db` is resolved once by the caller -
    qs.db is a property that calls the router."""
    connection = connections[db]
    built = lqs._lazy_built
    if built is None:
        built = lqs._lazy_built = _lazy_build(lqs, connection)
    if built is _NO_SHAPE:
        return _REALIZE
    shape, leafs = built
    # _fetch_mode is qs-level state (not on the Query) that changes what the
    # cached spec hydrates (state.fetch_mode/peers tracking) - key on it.
    key = (lqs.model, db, "lazy", fetch_mode(lqs), shape)
    if key in _LAZY_LEFT:
        return _REALIZE
    entry = _SHAPE_CACHE.get(key)
    if entry is None:
        entry = _lazy_fill(lqs, key, shape, leafs, connection)
        if entry is None:
            return _REALIZE
    return shape, leafs, entry, connection


def _lazy_rows(lqs):
    """list(qs) via the lazy path, or _REALIZE."""
    resolved = _lazy_entry(lqs, lqs.db)
    if resolved is _REALIZE:
        return _REALIZE
    _shape, leafs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return []
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        return []
    compiler = copy.copy(compiler)
    compiler.connection = connection
    return fetch_hydrate(
        spec,
        plan.ops,
        plan.helpers,
        execute_native(compiler, (sql, tuple(params)), False, GET_ITERATOR_CHUNK_SIZE),
    )


def _lazy_iter(lqs, db, chunk_size):
    """A generator for qs.iterator(), or None to materialize."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE:
        return None
    _shape, leafs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return iter(())
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        return iter(())
    compiler = copy.copy(compiler)
    compiler.connection = connection
    compiled = (sql, tuple(params))

    def gen():
        if connection.features.can_use_chunked_reads:
            # Same as MintModelIterable's chunked branch: hydrate_iter owns
            # the fetchmany loop; the finally closes on abandonment because
            # RowIter.drop() can't touch Python during teardown.
            it = hydrate_iter(
                execute_native(compiler, compiled, True, chunk_size),
                spec,
                plan.ops,
                plan.helpers,
            )
            try:
                yield from it
            finally:
                it.close()
        else:
            yield from fetch_hydrate(
                spec,
                plan.ops,
                plan.helpers,
                execute_native(compiler, compiled, False, chunk_size),
            )

    return gen()


# Bare per-(model, db) compilers for process_rhs() on lazily-built leaves
# when no compiled plan exists yet (count/exists hits). .connection is
# re-bound per call by _lazy_params.
_PARAM_COMPILERS = {}


def _param_compiler(model, db):
    compiler = _PARAM_COMPILERS.get((model, db))
    if compiler is None:
        compiler = _PARAM_COMPILERS[model, db] = Query(model).get_compiler(using=db)
    return compiler


def _lazy_single(lqs, kind):
    """count()/exists() on a lazy qs via the shape cache - no Query, no
    get_aggregation() clone, no as_sql() on a hit.

    Miss: replay ops, verify lazy_shape[:8] == _query_shape()[:8], run the
    stock call under _QS_CAPTURE and verify lazily-derived params match
    Django's captured params. Mismatch → _LAZY_LEFT → materialize forever."""
    db = lqs.db
    connection = connections[db]
    built = lqs._lazy_built
    if built is None:
        built = lqs._lazy_built = _lazy_build(lqs, connection)
    qs = None
    if built is _NO_SHAPE:
        qs = lqs._realize()
        return qs.count() if kind == "count" else qs.exists()
    shape, leafs = built
    if kind == "count":
        if shape[12] or shape[13] is not None:
            # Sliced counts wrap in an aggregate subquery - stock machinery.
            return _STOCK_COUNT(lqs._realize())
        key = (lqs.model, db, "count", shape[:8])
        prefix_exprs = ()
        empty = 0
        stock = _STOCK_COUNT
    else:
        key = (lqs.model, db, "exists", shape[:8] + (shape[12], shape[13]))
        prefix_exprs = (Value(1),)
        empty = False
        stock = _STOCK_EXISTS
    if key not in _LAZY_LEFT:
        entry = _SHAPE_CACHE.get(key)
        if entry is _LEFT_TO_DJANGO:
            return stock(lqs._realize())
        if entry is not None:
            if entry[0] is None:
                return empty
            prefix = _prefix_params(prefix_exprs, connection)
            if prefix is _UNEXTRACTABLE:
                return stock(lqs._realize())
            try:
                params = prefix + _lazy_params(leafs, _param_compiler(lqs.model, db), connection)
            except EmptyResultSet:
                return empty
            val = _fetch_one(connection, entry[0], tuple(params))
            if kind == "exists":
                return bool(val)
            return val[0] if val else 0
        # Miss: verify the lazy shape against the realized query, then
        # capture stock's SQL the same way _single_capture() does.
        qs = lqs._realize()
        real_shape = _query_shape(qs.query, connection)
        if real_shape is not None and real_shape[:8] == shape[:8]:
            cap = {}
            _QS_CAPTURE.current = cap
            try:
                result = stock(qs)
            finally:
                _QS_CAPTURE.current = None
            if cap:
                prefix = _prefix_params(prefix_exprs, connection)
                try:
                    extracted = (
                        _UNEXTRACTABLE
                        if prefix is _UNEXTRACTABLE
                        else prefix
                        + _lazy_params(leafs, _param_compiler(lqs.model, db), connection)
                    )
                except EmptyResultSet:
                    extracted = None
                if (
                    extracted is not None
                    and extracted is not _UNEXTRACTABLE
                    and same_values(list(cap["params"]), extracted)
                ):
                    if len(_SHAPE_CACHE) >= _MAX_SHAPES:
                        _SHAPE_CACHE.clear()
                        _LAZY_LEFT.clear()
                    _SHAPE_CACHE[key] = (cap["sql"],)
                else:
                    _LAZY_LEFT.add(key)
            elif _shape_matches_nothing(shape):
                if len(_SHAPE_CACHE) >= _MAX_SHAPES:
                    _SHAPE_CACHE.clear()
                    _LAZY_LEFT.clear()
                _SHAPE_CACHE[key] = (None,)
            else:
                # mint_execute_sql never captured - it's unpatched or the
                # inner query isn't SINGLE-shapeable; either way this key
                # can never hit, so don't pay the verify again.
                _LAZY_LEFT.add(key)
            return result
        _LAZY_LEFT.add(key)
    qs = qs if qs is not None else lqs._realize()
    return qs.count() if kind == "count" else qs.exists()


class LazyQuerySet(QuerySet):
    """A QuerySet that records whitelisted ops instead of building a Query.

    Constructed either lazily (base queryset + op tuple) or clone-style
    (model=/query=/using=/hints= kwargs, e.g. deepcopy()), in which case it
    materializes immediately. Every method not overridden here works because
    .query and _chain()/_clone() materialize transparently.
    """

    def __init__(self, base=None, ops=(), model=None, query=None, using=None, hints=None):
        if base is None:
            # Clone-style construction: stand up a fully materialized qs.
            self._lazy_base = None
            self._lazy_ops = ()
            self._lazy_built = None
            self._lazy_query = query
            self._realized = (
                QuerySet(model=model, query=query, using=using, hints=hints)
                if model is not None
                else None
            )
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._result_cache = None
            self._sticky_filter = False
            self._for_write = False
            self._cloning_enabled = True
            self._prefetch_related_lookups = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._fetch_mode = None
            self._defer_next_filter = False
            return
        self._lazy_base = base
        self._lazy_ops = ops
        self._lazy_built = None
        self._lazy_query = None
        self._realized = None
        self.model = base.model
        self._db = base._db
        self._hints = base._hints
        self._result_cache = None
        self._sticky_filter = getattr(base, "_sticky_filter", False)
        self._for_write = base._for_write
        self._cloning_enabled = getattr(base, "_cloning_enabled", True)
        self._defer_next_filter = getattr(base, "_defer_next_filter", False)
        self._prefetch_related_lookups = ()
        self._prefetch_done = False
        self._known_related_objects = getattr(base, "_known_related_objects", {})
        self._iterable_class = base._iterable_class
        self._fields = getattr(base, "_fields", None)
        self._fetch_mode = getattr(base, "_fetch_mode", None)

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

    def _realize(self):
        """Replay the recorded ops onto a real queryset."""
        if self._realized is None:
            if self._lazy_base is None:
                self._realized = QuerySet(model=self.model, query=self._lazy_query, using=self._db)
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
        for op in self._lazy_ops:
            if op[0] == "order_by":
                order_by = op[1]
                if not op[1]:
                    default_ordering = False
        return bool(order_by or (default_ordering and (self.model._meta.ordering or ())))

    def _fetch_all(self):
        if self._result_cache is None:
            # Once materialized (or externally mutated through .query), the
            # realized queryset is authoritative.
            rows = _REALIZE if self._realized is not None else _lazy_rows(self)
            if rows is _REALIZE:
                qs = self._realize()
                qs._fetch_all()
                self.__dict__.update(qs.__dict__)
                self._lazy_query = qs.query
            else:
                self._result_cache = rows
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()

    def iterator(self, chunk_size=None):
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
        if chunk_size is None:
            chunk_size = GET_ITERATOR_CHUNK_SIZE
        if self._realized is None and use_chunked_fetch:
            it = _lazy_iter(self, db, chunk_size)
            if it is not None:
                return it
        return self._realize().iterator(chunk_size)

    def count(self):
        if self._result_cache is not None:
            return len(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "count")
        return self._realized.count()

    def exists(self):
        if self._result_cache is not None:
            return bool(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "exists")
        return self._realized.exists()

    def all(self):
        if self._realized is None:
            return LazyQuerySet(self._lazy_base, self._lazy_ops)
        return self._realized.all()

    def __getitem__(self, k):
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
            return LazyQuerySet(self._lazy_base, self._lazy_ops + (("slice", k.start, k.stop),))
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


def mint_filter(self, *args, **kwargs):
    return _lazy_or_stock(self, "filter", _STOCK_FILTER, args, kwargs)


def mint_exclude(self, *args, **kwargs):
    return _lazy_or_stock(self, "exclude", _STOCK_EXCLUDE, args, kwargs)


def _lazy_or_stock(qs, kind, stock, args, kwargs):
    # A queryset in the deferred-filter pipeline (related_descriptors) or
    # with cloning disabled keeps stock semantics; flags travel to the
    # realized object for the call.
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if not qs._cloning_enabled:
            # Cloning-disabled filter mutates self's query and returns self.
            q = Q(*args, **kwargs)
            qs.query.add_q(~q if kind == "exclude" else q)
            return qs
        if qs._realized is not None:
            return stock(qs._realize(), *args, **kwargs)
        sliced = _ops_sliced(qs._lazy_ops)
        clean = True
    else:
        if not qs._cloning_enabled:
            return stock(qs, *args, **kwargs)
        sliced = qs.query.is_sliced
        clean = _base_is_clean(qs)
    if (args or kwargs) and sliced:
        raise TypeError("Cannot filter a query once a slice has been taken.")
    resolved = _resolve_specs(qs.model, kwargs) if kwargs else ((), dict(kwargs))
    if args or resolved is None or not clean:
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        return stock(target, *args, **kwargs)
    specs, norm_kwargs = resolved
    op = (kind, args, norm_kwargs, specs)
    if isinstance(qs, LazyQuerySet):
        return LazyQuerySet(qs._lazy_base, qs._lazy_ops + (op,))
    return LazyQuerySet(qs, (op,))


def mint_order_by(self, *field_names):
    if isinstance(self, LazyQuerySet):
        if not self._cloning_enabled:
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
            return LazyQuerySet(
                self._lazy_base, self._lazy_ops + (("order_by", tuple(field_names)),)
            )
        return _STOCK_ORDER_BY(self._realize(), *field_names)
    if self.query.is_sliced:
        raise TypeError("Cannot reorder a query once a slice has been taken.")
    if _order_fields_lazy_ok(self, field_names) and _base_is_clean(self):
        return LazyQuerySet(self, (("order_by", tuple(field_names)),))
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
        except Exception:
            return False
        if getattr(field, "is_relation", False) or len(parts) > 1:
            return False
    return True


def mint_reverse(self):
    if isinstance(self, LazyQuerySet):
        if not self._cloning_enabled:
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reverse a query once a slice has been taken.")
            self.query.standard_ordering = not self.query.standard_ordering
            return self
        if self._realized is not None:
            return _STOCK_REVERSE(self._realize())
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reverse a query once a slice has been taken.")
        return LazyQuerySet(self._lazy_base, self._lazy_ops + (("reverse",),))
    if self.query.is_sliced:
        raise TypeError("Cannot reverse a query once a slice has been taken.")
    if _base_is_clean(self):
        return LazyQuerySet(self, (("reverse",),))
    return _STOCK_REVERSE(self)


def mint_getitem(self, k):
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.__getitem__(self, k)
    if not isinstance(k, (int, slice)) or self._result_cache is not None:
        return _STOCK_GETITEM(self, k)
    if (
        isinstance(k, slice)
        and k.step is None
        and (k.start is None or k.start >= 0)
        and (k.stop is None or k.stop >= 0)
        and _base_is_clean(self)
    ):
        return LazyQuerySet(self, (("slice", k.start, k.stop),))
    return _STOCK_GETITEM(self, k)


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
    QuerySet.__getitem__ = _name_like(mint_getitem, _STOCK_GETITEM, "__getitem__")


def uninstall_lazy():
    QuerySet.filter = _STOCK_FILTER
    QuerySet.exclude = _STOCK_EXCLUDE
    QuerySet.order_by = _STOCK_ORDER_BY
    QuerySet.reverse = _STOCK_REVERSE
    QuerySet.__getitem__ = _STOCK_GETITEM
