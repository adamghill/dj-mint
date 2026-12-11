"""QuerySet iterables that hydrate (or convert) rows natively.

install() copies the Mint* __iter__ functions onto Django's own iterable
classes, so those functions must only rely on what every Django iterable
instance has; shared logic lives in module-level helpers, not methods.
"""

import inspect
from enum import IntEnum

from django.core.exceptions import EmptyResultSet
from django.db import DatabaseError, connections
from django.db.models.base import ModelState
from django.db.models.expressions import Value
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)

from ._djmint import (
    convert_iter,
    fetch_convert,
    fetch_hydrate,
    hydrate_iter,
    hydrate_tree,
)
from .compiler import (
    _LEFT_TO_DJANGO,
    _MAX_SHAPES,
    _QS_CAPTURE,
    _SHAPE_CACHE,
    _UNEXTRACTABLE,
    _extract_params,
    _query_shape,
    _shape_matches_nothing,
    _value_params,
    cached_compile,
    compile_query,
    execute_compiled,
    execute_native,
    same_values,
    shaped_compile,
)
from .conversion import (
    PASS,
    _plans_generation,
    cached_plan,
    column_signature,
    merged_plan,
)
from .eligibility import fetch_mode, ineligible_reason
from .exceptions import IneligibleError
from .hydration import hydrate_py, hydrate_rust, state_proto
from .specs import flat_query_plan, plain_root_columns, root_spec, tree_query_plan

# The stock __iter__ implementations, captured at import time. Every fallback
# calls these explicitly (never super().__iter__()), so install() can patch the
# stock classes in place without the fallbacks recursing into the fast path.
STOCK_ITER = {
    cls: cls.__dict__["__iter__"]
    for cls in (ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable)
}


def _fall_back(iterable, reason):
    """Iterate the stock way, recording why."""
    iterable.last_reason = reason
    return STOCK_ITER[ModelIterable](iterable)


class HydrateOnlyModelIterable(ModelIterable):
    """ModelIterable with the per-row from_db() replaced by a batched Rust call.

    Django's converters still run; hydration (including the select_related()
    tree) happens in Rust.
    """

    hydrate = staticmethod(hydrate_rust)
    last_reason = None  # set per iteration; handy in tests and benchmarks

    def __iter__(self):
        qs = self.queryset
        if reason := ineligible_reason(qs, allow_select_related=True):
            yield from _fall_back(self, reason)
            return
        self.last_reason = None
        db, query = qs.db, qs.query
        compiler = query.get_compiler(using=db)
        # Compile first: the compiled select is validated before the query runs.
        if (compiled := compile_query(compiler)) is None:
            return
        spec = None
        if query.select_related:
            try:
                spec = root_spec(compiler, qs, db)
            except IneligibleError as e:
                yield from _fall_back(self, str(e))
                return
        elif (plain := plain_root_columns(compiler)) is None:
            yield from _fall_back(self, "unexpected select shape")
            return
        else:
            model, attnames = plain
            proto = state_proto(db, fetch_mode(qs))
        fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
        converters = compiler.get_converters(fields)
        no_conversion = [PASS] * compiler.col_count
        # Iterate the result chunks the way results_iter() does - one element
        # per fetchmany() call - so cursor fetch timing (and server-side cursor
        # lifetime) matches stock Django exactly.
        for row_chunk in execute_compiled(compiler, compiled, self.chunked_fetch, self.chunk_size):
            rows = iter(row_chunk)
            if converters:
                rows = compiler.apply_converters(rows, converters)
            rows = list(rows)
            if spec is None:
                yield from self.hydrate(model, attnames, rows, ModelState, proto)
            else:
                yield from hydrate_tree(spec, rows, no_conversion, [])


class HydrateOnlyPyModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable with the hydration loop in pure Python. Isolates how much of the win needs Rust."""

    hydrate = staticmethod(hydrate_py)


def _model_plan(iterable):
    """(spec, plan, compiler, compiled) for a model read, a fallback reason
    string, or None when the query can't match any rows."""
    qs = iterable.queryset
    if reason := ineligible_reason(qs, allow_select_related=True, allow_annotations=True):
        return reason
    db, query = qs.db, qs.query
    # The shape cache covers cross-queryset reuse (the common case: a fresh
    # queryset per request). Shape-ineligible queries fall back to the
    # per-query cache (iterator() recompiles the same Query on every call) or
    # a plain compile.
    if (hit := shaped_compile(query, db)) is not None:
        compiler, compiled = hit
    elif iterable.chunked_fetch:
        compiler, compiled = cached_compile(query, db)
    else:
        compiler = query.get_compiler(using=db)
        compiled = compile_query(compiler)
    # Related models, annotations and the conversion plan are validated
    # against the compiled select before the query runs.
    if compiled is None:
        return None
    try:
        if query.select_related:
            spec, plan = tree_query_plan(compiler, qs, db)
        else:
            spec, plan = flat_query_plan(compiler, qs, db)
    except IneligibleError as e:
        return str(e)
    if spec is None:
        return "unexpected select shape"
    if plan is None:
        return "conversion plan"
    return spec, plan, compiler, compiled


def _model_list(iterable):
    """MintModelIterable's read as a plain list, for _fetch_all()."""
    planned = _model_plan(iterable)
    if isinstance(planned, str):
        iterable.last_reason = planned
        return list(STOCK_ITER[ModelIterable](iterable))
    iterable.last_reason = None
    if planned is None:
        return []
    spec, plan, compiler, compiled = planned
    return fetch_hydrate(
        spec,
        plan.ops,
        plan.helpers,
        execute_native(compiler, compiled, iterable.chunked_fetch, iterable.chunk_size),
    )


class MintModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable that also skips Django's per-column converter loop.

    Raw driver rows go straight to Rust, which applies native conversions where
    implemented (JSON, int->bool) and calls the real Django converters otherwise.
    Difference vs HydrateOnlyModelIterable: isolates the converter layer's headroom.
    Handles select_related() via hydrate_tree.
    """

    def __iter__(self):
        planned = _model_plan(self)
        if isinstance(planned, str):
            yield from _fall_back(self, planned)
            return
        self.last_reason = None
        if planned is None:
            return
        spec, plan, compiler, compiled = planned
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            # Server-side chunked reads: RowIter keeps stock's laziness - the
            # cursor is created+executed on the first next() (inside this
            # generator), chunks are fetched on demand, close on exhaustion.
            it = hydrate_iter(
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
                spec,
                plan.ops,
                plan.helpers,
            )
            try:
                yield from it
            finally:
                # cursor_iter's finally: close on abandonment too (a suspended
                # generator is closed by the GC - RowIter.drop() can't touch
                # Python, so the finally has to).
                it.close()
        else:
            yield from fetch_hydrate(
                spec,
                plan.ops,
                plan.helpers,
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
            )


class ValuesKind(IntEnum):
    """convert_rows() output shape."""

    DICT = 0  # values()
    TUPLE = 1  # values_list()
    FLAT = 2  # values_list(flat=True)


def _values_keys(query):
    """ValuesIterable's dict keys, in select order."""
    if query.selected:
        return list(query.selected)
    return [*query.extra_select, *query.values_select, *query.annotation_select]


def _values_plan(iterable, kind):
    """(keys, plan, compiler, compiled) for a values() read, "fallback" when
    the conversion plan can't reproduce apply_converters(), or None when the
    query can't match any rows."""
    qs = iterable.queryset
    if (hit := shaped_compile(qs.query, qs.db)) is not None:
        compiler, compiled = hit
    elif iterable.chunked_fetch:
        compiler, compiled = cached_compile(qs.query, qs.db)
    else:
        compiler = qs.query.get_compiler(qs.db)
        compiled = compile_query(compiler)
    if compiled is None:
        return None
    keys = _values_keys(qs.query) if kind is ValuesKind.DICT else []
    # The key captures the column layout and output names; converters for
    # non-Col columns are still resolved per query by merged_plan().
    key = (
        kind,
        qs.model,
        tuple(keys),
        column_signature(compiler),
        _plans_generation,
    )
    base, others = cached_plan(compiler.connection, "_dj_mint_col_plans", key, compiler)
    if (plan := merged_plan(compiler, base, others)) is None:
        return "fallback"
    if kind is ValuesKind.DICT and len(plan.ops) < len(keys):
        # The select carried more output names than the plan has columns
        # for (e.g. a combinator query's annotation ordering column);
        # fetch_convert() requires ops >= keys. Stock handles it.
        return "fallback"
    return keys, plan, compiler, compiled


def _values_list(iterable, kind, stock_cls):
    """A values() iterable's read as a plain list, for _fetch_all()."""
    planned = _values_plan(iterable, kind)
    if planned is None:
        return []
    if isinstance(planned, str):
        return list(STOCK_ITER[stock_cls](iterable))
    keys, plan, compiler, compiled = planned
    return fetch_convert(
        kind,
        keys,
        plan.ops,
        plan.helpers,
        execute_native(compiler, compiled, iterable.chunked_fetch, iterable.chunk_size),
    )


def _values_iter(kind, stock_cls):
    """__iter__ for the raw-fetch values() iterables.

    Eligibility is just "the conversion plan can reproduce apply_converters()";
    there's no model to check. Anything else falls back to the stock iterable.
    """
    stock_iter = STOCK_ITER[stock_cls]

    def __iter__(self):
        planned = _values_plan(self, kind)
        if planned is None:
            return
        if isinstance(planned, str):
            yield from stock_iter(self)
            return
        keys, plan, compiler, compiled = planned
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            it = convert_iter(
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
                kind,
                keys,
                plan.ops,
                plan.helpers,
            )
            try:
                yield from it
            finally:
                it.close()
        else:
            yield from fetch_convert(
                kind,
                keys,
                plan.ops,
                plan.helpers,
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
            )

    return __iter__


class MintValuesIterable(ValuesIterable):
    """values() dicts built in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.DICT, ValuesIterable)


class MintValuesListIterable(ValuesListIterable):
    """values_list() tuples built in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.TUPLE, ValuesListIterable)


class MintFlatValuesListIterable(FlatValuesListIterable):
    """values_list(flat=True) scalars converted in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.FLAT, FlatValuesListIterable)


_STOCK_FETCH_ALL = QuerySet._fetch_all

try:
    # Stock _fetch_all() reads chunked (server-side cursor) on some Django
    # versions and eagerly on others; mirror whichever this version does.
    _FETCH_ALL_CHUNKED = "chunked_fetch=True" in inspect.getsource(_STOCK_FETCH_ALL)
except (OSError, TypeError):
    _FETCH_ALL_CHUNKED = False


def _materialize(iterable):
    """list(iterable) for _fetch_all(): the native list for the patched
    iterable classes, list(iterable) for anything else."""
    if (lister := _MATERIALIZERS.get(type(iterable))) is not None:
        return lister(iterable)
    return list(iterable)


def _fetch_all(self):
    """QuerySet._fetch_all() that materialises eligible reads natively.

    _fetch_all() turns the iterable into a list immediately, so the __iter__
    generator and its per-row stepping are pure overhead here: fetch_*() hands
    back the finished list instead. The iterable is still constructed the way
    this Django's stock _fetch_all() constructs it, so cursor semantics
    (server-side chunked reads on versions that use them) are unchanged.
    """
    if self._result_cache is None:
        if _FETCH_ALL_CHUNKED:
            iterable = self._iterable_class(self, chunked_fetch=True)
        else:
            iterable = self._iterable_class(self)
        self._result_cache = _materialize(iterable)
    if self._prefetch_related_lookups and not self._prefetch_done:
        self._prefetch_related_objects()


_MATERIALIZERS = {
    ModelIterable: _model_list,
    MintModelIterable: _model_list,
    ValuesIterable: lambda it: _values_list(it, ValuesKind.DICT, ValuesIterable),
    MintValuesIterable: lambda it: _values_list(it, ValuesKind.DICT, ValuesIterable),
    ValuesListIterable: lambda it: _values_list(it, ValuesKind.TUPLE, ValuesListIterable),
    MintValuesListIterable: lambda it: _values_list(it, ValuesKind.TUPLE, ValuesListIterable),
    FlatValuesListIterable: lambda it: _values_list(it, ValuesKind.FLAT, FlatValuesListIterable),
    MintFlatValuesListIterable: lambda it: _values_list(
        it, ValuesKind.FLAT, FlatValuesListIterable
    ),
}


# --- count()/exists(): skip get_aggregation()/exists() machinery --------------
#
# The stock path builds a whole second Query (clone + add_annotation +
# resolve/masking for count(), clone + clear_select_clause for exists()) just
# to reach execute_sql(SINGLE). For whitelist shapes the emitted SQL depends
# only on the where tree (+ limits for exists(): ordering is cleared, high is
# clamped to <=1), so the first call captures Django's own compiled SQL via
# _QS_CAPTURE in mint_execute_sql() and later calls re-derive params from the
# source where exactly as _extract_params() does - same_values-verified on
# the capture, LEFT_TO_DJANGO on mismatch.

_STOCK_COUNT = QuerySet.count
_STOCK_EXISTS = QuerySet.exists


def _fetch_one(connection, sql, params):
    """execute_sql()'s SINGLE tail: open, execute, fetchone, close."""
    cursor = connection.cursor()
    try:
        cursor.execute(sql, tuple(params))
    except Exception as e:
        # Might fail for server-side cursors (e.g. connection closed)
        try:
            cursor.close()
        except DatabaseError:
            raise e from None
        raise
    try:
        return cursor.fetchone()
    finally:
        cursor.close()


def _prefix_params(prefix_exprs, connection):
    params = []
    for expr in prefix_exprs:
        expr_params = _value_params(expr, connection)
        if expr_params is _UNEXTRACTABLE:
            return _UNEXTRACTABLE
        params.extend(expr_params)
    return params


def _single_capture(self, stock, key, shape, prefix_exprs):
    """Run the stock call with SQL capture armed; on success store
    (captured sql,) under key if the re-derived params match Django's."""
    db = self.db
    connection = connections[db]
    cap = {}
    _QS_CAPTURE.current = cap
    try:
        result = stock(self)
    finally:
        _QS_CAPTURE.current = None
    if cap:
        try:
            compiler = self.query.get_compiler(using=db)
            prefix = _prefix_params(prefix_exprs, connection)
            extracted = (
                _UNEXTRACTABLE
                if prefix is _UNEXTRACTABLE
                else prefix
                + _extract_params(compiler, self.query.where, self.query.group_by is not None)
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
            _SHAPE_CACHE[key] = (cap["sql"],)
        else:
            _SHAPE_CACHE[key] = _LEFT_TO_DJANGO
    elif _shape_matches_nothing(shape):
        if len(_SHAPE_CACHE) >= _MAX_SHAPES:
            _SHAPE_CACHE.clear()
        _SHAPE_CACHE[key] = (None,)
    return result


def _single_hit(self, connection, sql, prefix_exprs):
    """The cached-SQL path shared by count()/exists(): re-derive the where
    params and run the SINGLE tail. None on a provably-empty where;
    _UNEXTRACTABLE when a prefix literal can't be reproduced."""
    prefix = _prefix_params(prefix_exprs, connection)
    if prefix is _UNEXTRACTABLE:
        return _UNEXTRACTABLE
    compiler = self.query.get_compiler(using=self.db)
    try:
        params = prefix + _extract_params(
            compiler, self.query.where, self.query.group_by is not None
        )
    except EmptyResultSet:
        return None
    return _fetch_one(connection, sql, params)


def mint_count(self):
    """QuerySet.count() that skips get_aggregation() + as_sql() on cached
    shapes (see the note above)."""
    if self._result_cache is not None:
        return len(self._result_cache)
    query = self.query
    if query.is_sliced:
        # A sliced count wraps the query in a subquery; its LIMIT params are
        # backend-parametrised and outside the where-only extraction.
        return _STOCK_COUNT(self)
    db = self.db
    connection = connections[db]
    shape = _query_shape(query, connection)
    if shape is None:
        return _STOCK_COUNT(self)
    # get_aggregation() clears ordering and limits on the outer query, so
    # only positions 0..7 (select/deferred/aliases/where) shape the SQL;
    # annotations/group_by (14:16) still do - annotate(Count).count() wraps
    # a GROUP BY subquery where a plain count() does not.
    key = (query.model, db, "count", shape[:8] + shape[14:16])
    entry = _SHAPE_CACHE.get(key)
    if entry is not None:
        if entry is _LEFT_TO_DJANGO:
            return _STOCK_COUNT(self)
        if entry[0] is None:
            return 0
        val = _single_hit(self, connection, entry[0], ())
        if val is _UNEXTRACTABLE:
            return _STOCK_COUNT(self)
        # EmptyResultSet can only arise from a value-dependent 'in' becoming
        # empty; the fallthrough matches stock's empty_set_result path
        # (COUNT's empty value is 0).
        return val[0] if val else 0
    return _single_capture(self, _STOCK_COUNT, key, shape, ())


def mint_exists(self):
    """QuerySet.exists() that skips the exists() clone + as_sql() on cached
    shapes."""
    if self._result_cache is not None:
        return bool(self._result_cache)
    query = self.query
    db = self.db
    connection = connections[db]
    shape = _query_shape(query, connection)
    if shape is None:
        return _STOCK_EXISTS(self)
    # exists() clears ordering but keeps low_mark and clamps high_mark to 1
    # (min), so the source limits stay in the key; annotations/group_by
    # (14:16) shape the emitted SQL too.
    key = (query.model, db, "exists", shape[:8] + shape[14:16] + shape[-2:])
    entry = _SHAPE_CACHE.get(key)
    if entry is not None:
        if entry is _LEFT_TO_DJANGO:
            return _STOCK_EXISTS(self)
        if entry[0] is None:
            return False
        # The 'a' select of an exists query is Value(1): one literal param,
        # db-prepped by _value_params and verified at capture time.
        val = _single_hit(self, connection, entry[0], (Value(1),))
        return _STOCK_EXISTS(self) if val is _UNEXTRACTABLE else bool(val)
    return _single_capture(self, _STOCK_EXISTS, key, shape, (Value(1),))
