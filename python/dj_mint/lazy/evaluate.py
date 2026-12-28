"""Run a recorded chain: rows, count() and exists(), from the shape cache or by filling it."""

from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models.expressions import Value
from django.db.models.query import GET_ITERATOR_CHUNK_SIZE, ModelIterable

from .._djmint import convert_iter, fetch_convert, fetch_hydrate, hydrate_iter
from ..cache import LEFT_TO_DJANGO, MAX_SHAPES, SHAPE_CACHE, ShapeCache
from ..eligibility import fetch_mode
from ..execute import CompileCache, compile_fingerprint, detach_compiler, execute_rows
from ..iterables import (
    DEFAULT_FETCH_MODE,
    MintModelIterable,
    finish_rows,
    finished_rows,
    model_plan,
    values_plan,
)
from ..shape import query_shape, same_values, shape_matches_nothing
from ..single import (
    QS_CAPTURE,
    STOCK_COUNT,
    STOCK_EXISTS,
    UNEXTRACTABLE,
    fetch_one,
    single_key,
    stock_execute,
)
from .build import _NO_SHAPE, _UNSEEN, _VALUES_KINDS, _lazy_built
from .params import _annotation_params, _lazy_params, _single_params

_REALIZE = object()


# Lazy shapes proven divergent from the real query's shape (or whose lazy
# params didn't match): never retried. Separate from SHAPE_CACHE so lazy
# bookkeeping can't masquerade as cached SQL and the cache stays shareable.
class _BoundedSet(set):
    """A set that forgets everything when it fills up. For _LAZY_LEFT that is safe: a forgotten
    divergent shape is simply re-verified (and re-marked) on its next evaluation."""

    def add(self, item):
        if len(self) >= MAX_SHAPES:
            self.clear()
        super().add(item)


_LAZY_LEFT = _BoundedSet()


def _lazy_fill(lqs, key, lazy_shape, leafs, connection, ann_exprs=()):
    """_fill() with the caller's already-resolved database pinned on the scratch queryset.

    `qs.db` is a router call, and routers can see (and count) every call: the caller resolved
    it once for this evaluation, so the verifying queryset must not ask again. The pin is
    removed afterwards - the realized queryset is latched onto `lqs`, and later evaluations
    must consult the router themselves, as stock does."""
    qs = lqs._realize()
    pinned = qs._db is None
    if pinned:
        qs._db = connection.alias
    try:
        return _fill(lqs, key, lazy_shape, leafs, connection, ann_exprs)
    finally:
        if pinned:
            qs._db = None


def _fill(lqs, key, lazy_shape, leafs, connection, ann_exprs=()):
    """Shape-miss path: replay the ops onto a real queryset, verify the lazy
    key reproduces query_shape() and lazy params reproduce as_sql()'s
    params, then store Django's own (sql, spec, plan, compiler)."""
    qs = lqs._realize()
    real_shape = query_shape(qs.query, connection)
    if real_shape is None or real_shape != lazy_shape:
        _LAZY_LEFT.add(key)
        return None
    if qs._iterable_class is ModelIterable:
        planned = model_plan(MintModelIterable(qs))
        vkeys = None
    else:
        kind = _VALUES_KINDS.get(qs._iterable_class)
        if kind is None:
            return None
        it_cls, vkind = kind
        planned = values_plan(it_cls(qs), vkind)
        vkeys = (vkind,)
    if isinstance(planned, str):
        return None
    if planned is None:
        # Provably-empty shapes can cache the empty answer; value-dependent
        # empties (in=[]) cannot.
        if shape_matches_nothing(lazy_shape):
            SHAPE_CACHE.put(key, (None, None, None, None))
        return None
    if vkeys is None:
        spec, plan, compiler, compiled = planned
    else:
        keys, plan, compiler, compiled = planned
        spec = ("values", vkeys[0], keys)
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        params = UNEXTRACTABLE
    if params is UNEXTRACTABLE or not same_values(list(compiled[1]), params):
        _LAZY_LEFT.add(key)
        return None
    # Global entries get a detached compiler (no Query values); this call keeps the real one.
    # model_plan()/values_plan() compiled through shaped_compile(), which has usually just
    # stored this very compiler, detached, under the plain shape key: share that copy instead of
    # detaching again (entries are read-only; every user copies before binding a connection).
    real_key = (qs.model, key[1], real_shape)
    stored = SHAPE_CACHE.get(real_key)
    if type(stored) is tuple and stored[1] is not None and stored[1] == compiled[0]:
        detached = stored[0]
    else:
        detached = detach_compiler(compiler)
    entry = (compiled[0], spec, plan, detached)
    SHAPE_CACHE.put(key, entry)
    # _realize() latches onto the lqs, so later evals route through the
    # realized qs - shaped_compile() under the plain shape key for rows,
    # cached_compile()'s per-Query fingerprint for iterator(). Seed both
    # with the same compiler/sql rather than pay a second as_sql().
    SHAPE_CACHE.put_if_absent(real_key, (detached, compiled[0]))
    # Compiling mutates the query: select_related joins materialize into
    # alias_map during as_sql(). The latched _realized queryset therefore
    # reports a different shape on later evals - seed that key too.
    post_shape = query_shape(qs.query, connection)
    if post_shape is not None and post_shape != real_shape:
        SHAPE_CACHE.put_if_absent((qs.model, key[1], post_shape), (detached, compiled[0]))
    # `detached`, not `compiler`: the latter would make a Query <-> compiler reference cycle.
    qs.query._dj_mint_compile = CompileCache(
        (key[1], compile_fingerprint(qs.query), detached, compiled)
    )
    return entry


def _lazy_entry(lqs, db):
    """(shape, leaf_specs, entry, connection) from the lazy cache, or _REALIZE
    to materialize. entry = (sql, spec, plan, compiler); sql is None when the
    shape can provably match nothing. `db` is resolved once by the caller -
    qs.db is a property that calls the router."""
    if (
        lqs._fetch_mode is not DEFAULT_FETCH_MODE
        and _tracks_peers(lqs)
        and any(op[0] in ("select_related", "sr_clear") for op in lqs._lazy_ops)
    ):
        # FETCH_PEERS keeps one peer list per select_related() relation: stock does that
        # (eligibility.ineligible_reason). Decide before building a shape the read can't use.
        return _REALIZE
    connection = connections[db]
    built = _lazy_built(lqs, connection, db)
    if built is _NO_SHAPE:
        return _REALIZE
    if built is _UNSEEN:
        return _UNSEEN
    shape, leafs, vkind, ann_exprs = built
    # _fetch_mode is qs-level state (not on the Query) that changes what the
    # cached spec hydrates (state.fetch_mode/peers tracking) - key on it.
    # vkind distinguishes values()/values_list()/flat, which share a shape.
    key = (lqs.model, db, "lazy", fetch_mode(lqs), vkind, shape)
    if key in _LAZY_LEFT:
        return _REALIZE
    entry = SHAPE_CACHE.get(key)
    if entry is None:
        entry = _lazy_fill(lqs, key, shape, leafs, connection, ann_exprs)
        if entry is None:
            return _REALIZE
    return shape, leafs, ann_exprs, entry, connection


def _tracks_peers(lqs):
    """A model read under FETCH_PEERS (values() ignores the mode). Identity with the default
    mode first, so the usual queryset makes no call."""
    mode = lqs._fetch_mode
    return (
        mode is not None
        and mode is not DEFAULT_FETCH_MODE
        and lqs._fields is None
        and getattr(mode, "track_peers", False)
    )


def _lazy_rows(lqs, db):
    """list(qs) via the lazy path, or _REALIZE / _UNSEEN. `db` is resolved once by the caller."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE or resolved is _UNSEEN:
        return resolved
    _shape, leafs, ann_exprs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return []
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        return []
    rows = execute_rows(
        connection,
        (sql, tuple(params)),
        False,
        GET_ITERATOR_CHUNK_SIZE,
        compiler.col_count if compiler.has_extra_select else None,
    )
    if isinstance(spec, tuple) and spec[0] == "values":
        return fetch_convert(spec[1], spec[2], plan.native, plan.helpers, rows)
    objs = fetch_hydrate(spec, plan.native, plan.helpers, rows)
    if lqs._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(lqs):
        finish_rows(objs, [], None)
    return objs


def _lazy_iter(lqs, db, chunk_size):
    """A generator for qs.iterator(), or None to materialize."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE or resolved is _UNSEEN:
        return None
    _shape, leafs, ann_exprs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return iter(())
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        return iter(())
    compiled = (sql, tuple(params))
    col_count = compiler.col_count if compiler.has_extra_select else None
    peers = [] if lqs._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(lqs) else None

    def gen():
        if connection.features.can_use_chunked_reads:
            # Same as MintModelIterable's chunked branch: hydrate_iter owns
            # the fetchmany loop; the finally closes on abandonment because
            # RowIter.drop() can't touch Python during teardown.
            if isinstance(spec, tuple) and spec[0] == "values":
                it = convert_iter(
                    execute_rows(connection, compiled, True, chunk_size, col_count),
                    spec[1],
                    spec[2],
                    plan.native,
                    plan.helpers,
                )
            else:
                it = hydrate_iter(
                    execute_rows(connection, compiled, True, chunk_size, col_count),
                    spec,
                    plan.native,
                    plan.helpers,
                )
            try:
                yield from it if peers is None else finished_rows(it, peers, None)
            finally:
                it.close()
        # No chunked reads: stock still asks for the chunked cursor (a server-side cursor on
        # Postgres) and then fetches everything - so does execute_native(chunked=True).
        elif isinstance(spec, tuple) and spec[0] == "values":
            yield from fetch_convert(
                spec[1],
                spec[2],
                plan.native,
                plan.helpers,
                execute_rows(connection, compiled, True, chunk_size, col_count),
            )
        else:
            objs = fetch_hydrate(
                spec,
                plan.native,
                plan.helpers,
                execute_rows(connection, compiled, True, chunk_size, col_count),
            )
            yield from objs if peers is None else finished_rows(objs, peers, None)

    return gen()


def _realize_pinned(lqs, db, pins):
    """lqs._realize() with the caller's resolved database pinned (see _lazy_fill): a stock
    count()/exists() on the realized queryset must not ask the router a second time."""
    qs = lqs._realize()
    if qs._db is None:
        qs._db = db
        pins.append(qs)
    return qs


def _lazy_single(lqs, kind):
    db = lqs.db
    pins = []
    try:
        return _single(lqs, kind, db, pins)
    finally:
        for qs in pins:  # later evaluations consult the router themselves, as stock does
            qs._db = None


# (model, db, kind, "annotated", lazy shape) -> LEFT_TO_DJANGO | True: whether count()/exists()
# over an annotated chain of this shape is one mint_count()/mint_exists() can serve.
_ANN_SINGLE = ShapeCache(kind="shapes")


def _has_aggregate_annotation(lqs):
    return any(
        res.contains_aggregate
        for op in lqs._lazy_ops
        if op[0] == "annotate"
        for _alias, _raw, res in op[1]
    )


def _single(lqs, kind, db, pins):
    """count()/exists() on a lazy qs via the shape cache - no Query, no
    get_aggregation() clone, no as_sql() on a hit.

    Miss: replay ops, verify lazy_shape[:8] and the joins [13] against query_shape(), run the
    stock call under QS_CAPTURE and verify lazily-derived params match
    Django's captured params. Mismatch → _LAZY_LEFT → materialize forever."""
    connection = connections[db]
    built = _lazy_built(lqs, connection, db)
    qs = None
    if built is _UNSEEN:
        # First sight: plain stock (the second sight builds this chain's shape and captures).
        qs = _realize_pinned(lqs, db, pins)
        with stock_execute():
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
    if built is _NO_SHAPE:
        qs = _realize_pinned(lqs, db, pins)
        if _has_aggregate_annotation(lqs):
            with stock_execute():
                return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        return qs.count() if kind == "count" else qs.exists()
    shape, leafs, _vkind, ann_exprs = built
    whole = False
    if ann_exprs and not shape[-3] and not _annotation_params(lqs.model, db, connection, ann_exprs):
        # An annotated chain whose annotations put no params in the SQL (F, Sum("x"), Count, Lower...):
        # its count()/exists() SQL - GROUP BY, the wrapping subquery and all - is a function of the
        # whole lazy shape, and its params are the filters' alone, in where/having order
        # (_ops_leafs_ann). Keyed by the whole shape and verified against Django's captured params
        # like a sliced count. Annotations with params stay below: where those land (the select,
        # GROUP BY, both) is not something the leaf order describes.
        whole = True
    if ann_exprs and not whole:
        # count()/exists() over annotated queries wraps the GROUP BY in a
        # subquery - stock machinery handles the rewrite. mint_count()/mint_exists() can still
        # cache some of them (non-aggregate annotations); the rest are left to Django for good,
        # and once this chain's shape is known to be one of those, skip their attempt (a
        # query_shape() walk, a capture, mint_execute_sql()'s own shape walk) entirely.
        akey = (lqs.model, db, kind, "annotated", shape)
        qs = _realize_pinned(lqs, db, pins)
        verdict = _ANN_SINGLE.get(akey)
        if verdict is LEFT_TO_DJANGO:
            # Not under stock_execute(): the query stock compiles may still be one
            # mint_execute_sql() serves from its own cache (an exists() whose annotation it drops).
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        if _has_aggregate_annotation(lqs):
            # A GROUP BY query (wrapped, for count()), which mint_execute_sql() has no shape for:
            # stock, without building one.
            with stock_execute():
                return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        result = qs.count() if kind == "count" else qs.exists()
        if verdict is None:
            # Decided once per shape, and only once mint_count()/mint_exists() have decided
            # it themselves: whether they serve it (then keep calling them) or left it to
            # Django. Their first sights run plain and capture nothing, so an empty entry is
            # no verdict yet - recording True then kept a shape they later left to Django
            # paying for their attempt on every call.
            real = query_shape(qs.query, connection)
            if real is None:
                _ANN_SINGLE.put(akey, LEFT_TO_DJANGO)
            else:
                entry = SHAPE_CACHE.get(single_key(qs.model, db, kind, real))
                if entry is not None:
                    _ANN_SINGLE.put(akey, LEFT_TO_DJANGO if entry is LEFT_TO_DJANGO else True)
        return result
    if shape[-3]:
        # DISTINCT changes count()'s and exists()'s SQL; their cache keys don't carry it.
        qs = _realize_pinned(lqs, db, pins)
        return qs.count() if kind == "count" else qs.exists()
    sliced_count = False
    if whole:
        key = (lqs.model, db, kind + "_annotated", shape)
        verified = len(shape)
        prefix_exprs = () if kind == "count" else (Value(1),)
        empty = 0 if kind == "count" else False
        stock = STOCK_COUNT if kind == "count" else STOCK_EXISTS
    elif kind == "count":
        if shape[-2] or shape[-1] is not None:
            sliced_count = True
            # A sliced count wraps the sliced query in a subquery, ordering included: its SQL
            # depends on the whole shape (the limits are literals in the text, not params).
            key = (lqs.model, db, "count_sliced", shape)
            verified = len(shape)
        else:
            # The join conditions (13) as well as the where: on a self-relation they are all
            # that tells parent (parent_id = T2.id) from children (id = T2.parent_id).
            key = (lqs.model, db, "count", shape[:8], shape[13])
            verified = 8
        prefix_exprs = ()
        empty = 0
        stock = STOCK_COUNT
    else:
        key = (lqs.model, db, "exists", shape[:8] + shape[-2:], shape[13])
        verified = 8
        prefix_exprs = (Value(1),)
        empty = False
        stock = STOCK_EXISTS
    if key not in _LAZY_LEFT:
        entry = SHAPE_CACHE.get(key)
        if entry is LEFT_TO_DJANGO:
            return stock(_realize_pinned(lqs, db, pins))
        if entry is not None:
            if entry[0] is None:
                return empty
            try:
                params = _single_params(prefix_exprs, leafs, lqs.model, db, connection)
            except EmptyResultSet:
                return empty
            if params is UNEXTRACTABLE:
                return stock(_realize_pinned(lqs, db, pins))
            val = fetch_one(connection, entry[0], tuple(params))
            if kind == "exists":
                return bool(val)
            return val[0] if val else 0
        # Miss: verify the lazy shape against the realized query, then
        # capture stock's SQL the same way single_capture() does.
        qs = _realize_pinned(lqs, db, pins)
        real_shape = query_shape(qs.query, connection)
        if (
            real_shape is not None
            and real_shape[:verified] == shape[:verified]
            and real_shape[13] == shape[13]
        ):
            # Only a sliced count may capture a count() that wraps a subquery: a grouped one
            # looks the same, and its SQL depends on ordering, which the plain count key omits.
            cap: dict = {"whole": True} if whole else {"wrapped": True} if sliced_count else {}
            QS_CAPTURE.current = cap
            try:
                result = stock(qs)
            finally:
                QS_CAPTURE.current = None
            if "sql" in cap:
                try:
                    extracted = _single_params(prefix_exprs, leafs, lqs.model, db, connection)
                except EmptyResultSet:
                    extracted = None
                if (
                    extracted is not None
                    and extracted is not UNEXTRACTABLE
                    and same_values(list(cap["params"]), extracted)
                ):
                    SHAPE_CACHE.put(key, (cap["sql"],))
                else:
                    _LAZY_LEFT.add(key)
            elif shape_matches_nothing(shape):
                SHAPE_CACHE.put(key, (None,))
            else:
                # mint_execute_sql never captured - it's unpatched or the
                # inner query isn't SINGLE-shapeable; either way this key
                # can never hit, so don't pay the verify again.
                _LAZY_LEFT.add(key)
            return result
        _LAZY_LEFT.add(key)
    qs = qs if qs is not None else _realize_pinned(lqs, db, pins)
    if whole and _has_aggregate_annotation(lqs):
        with stock_execute():
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
    return qs.count() if kind == "count" else qs.exists()
