"""count() / exists() / aggregate() and every other execute_sql(SINGLE) read.

count()/exists()/aggregate() funnel through compiler.execute_sql(SINGLE);
the same shape-cache machinery lets repeated calls skip as_sql(). The
whitelist is narrower than the row path's: the select must be made of
Value literals and parameter-free Aggregates over whitelisted aliases
(AggregateQuery wrappers for sliced/distinct counts carry none or extra
aliases).
"""

import contextlib
import threading

from django.core.exceptions import EmptyResultSet
from django.db import DatabaseError, connections
from django.db.models import QuerySet
from django.db.models.expressions import Value
from django.db.models.sql.compiler import GET_ITERATOR_CHUNK_SIZE, MULTI, SINGLE, SQLCompiler
from django.db.models.sql.query import Query

from .cache import LEFT_TO_DJANGO, SHAPE_CACHE, SHAPE_SEEN
from .mode import MODE
from .shape import (
    expr_sig,
    extract_params,
    join_spec,
    plain_joins,
    query_shape,
    same_values,
    shape_matches_nothing,
    where_sig,
)


def _single_shape(query, connection):
    """Structural fingerprint of a cacheable execute_sql(SINGLE) query."""
    if (
        type(query) is not Query  # a project's own can compile differently
        or query.model is None
        or query.select_related
        or query.extra
        or query.extra_select
        or query.extra_select_mask
        or query.extra_tables
        or query.extra_order_by
        or query.combinator
        or query.group_by
        or query.distinct
        or query.distinct_fields
        or query.select_for_update
        or query.select_for_update_nowait
        or query.select_for_update_skip_locked
        or query.select_for_update_of
        or getattr(query, "select_for_no_key_update", False)
        or getattr(query, "set_returning", False)
        or query.filter_is_sticky
        or query.subquery
        # AggregateQuery (sliced/distinct count) wraps an inner query.
        or getattr(query, "inner_query", None)
        or getattr(query, "_filtered_relations", None)
        or getattr(query, "explain_info", None)
        or query.default_cols
        or query.select
        or query.values_select
        or query.selected is not None
        # Aggregation masks annotations out of annotation_select; anything
        # left in annotations but unselected is outside the whitelist.
        or set(query.annotations) != set(query.annotation_select)
        or not query.annotation_select
    ):
        return None
    base_table = query.model._meta.db_table
    # Same allowance as query_shape: every alias must be a plain keyed
    # Join/BaseTable; an empty alias_map means no joins were ever resolved.
    if not plain_joins(query):
        return None
    where = where_sig(query.where, base_table, connection, query.alias_map)
    if where is None:
        return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    select_sig = []
    for alias, expr in query.annotation_select.items():
        sig = expr_sig(expr, base_table, query.alias_map, connection)
        if sig is None:
            return None
        select_sig.append((alias, sig))
    return (
        tuple(getattr(query, "_lookup_joins", ())),
        frozenset(query.used_aliases),
        frozenset(query.external_aliases),
        tuple(select_sig),
        tuple(query.order_by),
        tuple(getattr(query.get_meta(), "ordering", None) or ()),
        query.default_ordering,
        where,  # index 7: shape_matches_nothing() reads it there
        query.standard_ordering,
        join_spec(query),
        # Which aliases reach the FROM clause (refcount > 0): get_aggregation() drops an unused
        # annotation but keeps the join it referenced, so annotate(F("fk__x")).count() and a
        # plain count() whose fk filter left the same join trimmed (refcount 0) differ only here.
        tuple(bool(query.alias_refcount[alias]) for alias in query.alias_map),
        query.low_mark,
        query.high_mark,
    )


UNEXTRACTABLE = object()


def value_params(expr, connection):
    """Value.as_sql()'s param contribution: the db-prepped literal (or none
    for NULL literals). UNEXTRACTABLE when a field placeholder supersedes."""
    val = expr.value
    field = expr._output_field_or_none
    if field is not None:
        prep = field.get_db_prep_save if expr.for_save else field.get_db_prep_value
        val = prep(val, connection=connection)
        if hasattr(field, "get_placeholder_sql"):
            return UNEXTRACTABLE
    if val is None:
        return ()
    return (val,)


def _single_params(compiler, query):
    """Params as_sql() would emit: select-clause params first (compiling
    each annotation_select expr reproduces literals, transform-internal
    params and any restructuring), then the where tree's process_rhs()
    params."""
    params = []
    for expr in query.annotation_select.values():
        _, ps = compiler.compile(expr)
        params.extend(ps)
    params.extend(extract_params(compiler, query.where, query.group_by is not None))
    return params


STOCK_EXECUTE_SQL = SQLCompiler.execute_sql

# Set by mint_count()/mint_exists() while delegating a shape miss to the
# stock path: the compiled (sql, params) the SINGLE query actually ran is
# captured here so the source-query-keyed entry can store Django's own SQL.
QS_CAPTURE = threading.local()


def mint_execute_sql(
    self, result_type=MULTI, chunked_fetch=False, chunk_size=GET_ITERATOR_CHUNK_SIZE
):
    """SQLCompiler.execute_sql that serves cacheable SINGLE reads (count(),
    exists(), aggregate()) from the shape cache, skipping as_sql().

    Everything else - MULTI row reads, chunked iterators, ROW_COUNT writes,
    cursor passthroughs - is handed to the stock method untouched.
    """
    if result_type != SINGLE or chunked_fetch or MODE.depth or getattr(QS_CAPTURE, "bypass", False):
        return STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
    query = self.query
    shape = _single_shape(query, self.connection)
    if shape is None:
        cap = getattr(QS_CAPTURE, "current", None)
        if not (
            cap
            and (
                cap.get("whole")
                or (cap.get("wrapped") and getattr(query, "inner_query", None) is not None)
            )
        ):
            if cap is not None:
                # The caller's shape ran a SINGLE query this function has no shape for (GROUP
                # BY, a wrapped aggregate): it will never capture, so the caller can stop trying.
                cap["uncached"] = True
            return STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
        # A count() of a sliced queryset: its SQL wraps the sliced query in a subquery. Not
        # cached here (there is no shape for the wrapper); run it as stock does, and hand the
        # compiled SQL to the caller, which keys it by the source query's shape. "whole": the
        # caller keys by the source query's whole shape (an annotated chain's count()/exists(),
        # GROUP BY included), so any SINGLE query it runs may be handed back the same way.
        try:
            sql, params = self.as_sql()
            if not sql:
                raise EmptyResultSet
        except EmptyResultSet:
            return None
        return _run_single(self, sql, params, cap)
    key = (query.model, self.using, "single", shape)
    entry = SHAPE_CACHE.get(key)
    if entry is LEFT_TO_DJANGO:
        return STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
    if entry is not None:
        sql, col_count = entry
        if sql is None:
            return None
        try:
            params = _single_params(self, query)
        except EmptyResultSet:
            return None
        self.col_count = col_count
    else:
        cap = getattr(QS_CAPTURE, "current", None)
        if cap is None and SHAPE_SEEN.first_sight(key):
            # First sight of a direct SINGLE query (a capturing caller already decided to fill).
            return STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
        try:
            sql, params = self.as_sql()
            if not sql:
                raise EmptyResultSet
        except EmptyResultSet:
            # A provably-empty shape (in=[], [n:n]) can cache the empty
            # answer; a value-dependent one must not (a same-shape in-range
            # query would wrongly inherit it).
            if shape_matches_nothing(shape):
                SHAPE_CACHE.put(key, (None, None))
            return None
        try:
            extracted = _single_params(self, query)
        except EmptyResultSet:
            extracted = None
        if extracted is not None and same_values(list(params), extracted):
            SHAPE_CACHE.put(key, (sql, self.col_count))
        else:
            SHAPE_CACHE.put(key, LEFT_TO_DJANGO)
    return _run_single(self, sql, params, getattr(QS_CAPTURE, "current", None))


def _run_single(self, sql, params, cap):
    """execute_sql()'s SINGLE tail, unchanged, after recording what ran for the caller."""
    if cap is not None:
        cap["sql"], cap["params"] = sql, params
    cursor = self.connection.cursor()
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
        val = cursor.fetchone()
        if val:
            return val[0 : self.col_count]
        return val
    finally:
        cursor.close()


# --- count()/exists(): skip get_aggregation()/exists() machinery --------------
#
# The stock path builds a whole second Query (clone + add_annotation +
# resolve/masking for count(), clone + clear_select_clause for exists()) just
# to reach execute_sql(SINGLE). For whitelist shapes the emitted SQL depends
# only on the where tree (+ limits for exists(): ordering is cleared, high is
# clamped to <=1), so the first call captures Django's own compiled SQL via
# QS_CAPTURE in mint_execute_sql() and later calls re-derive params from the
# source where exactly as extract_params() does - same_values-verified on
# the capture, LEFT_TO_DJANGO on mismatch.

STOCK_COUNT = QuerySet.count
STOCK_EXISTS = QuerySet.exists


def fetch_one(connection, sql, params):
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


def prefix_params(prefix_exprs, connection):
    params = []
    for expr in prefix_exprs:
        expr_params = value_params(expr, connection)
        if expr_params is UNEXTRACTABLE:
            return UNEXTRACTABLE
        params.extend(expr_params)
    return params


def single_capture(self, stock, key, shape, prefix_exprs):
    """Run the stock call with SQL capture armed; on success store
    (captured sql,) under key if the re-derived params match Django's.
    A key's first sight runs plain stock and captures nothing (cache.SeenSet)."""
    if SHAPE_SEEN.first_sight(key):
        with stock_execute():
            return stock(self)
    db = self.db
    connection = connections[db]
    cap = {}
    QS_CAPTURE.current = cap
    try:
        result = stock(self)
    finally:
        QS_CAPTURE.current = None
    if "sql" in cap:
        try:
            compiler = self.query.get_compiler(using=db)
            prefix = prefix_params(prefix_exprs, connection)
            extracted = (
                UNEXTRACTABLE
                if prefix is UNEXTRACTABLE
                else prefix
                + extract_params(compiler, self.query.where, self.query.group_by is not None)
            )
        except EmptyResultSet:
            extracted = None
        if (
            extracted is not None
            and extracted is not UNEXTRACTABLE
            and same_values(list(cap["params"]), extracted)
        ):
            SHAPE_CACHE.put(key, (cap["sql"],))
        else:
            SHAPE_CACHE.put(key, LEFT_TO_DJANGO)
    elif cap.get("uncached"):
        # Stock ran SQL mint_execute_sql() cannot cache, so every later call would repeat this
        # capture attempt (query_shape(), the stock call, the capture bookkeeping) for nothing.
        # An empty capture without it (an EmptyResultSet that may depend on the values) still
        # records nothing.
        SHAPE_CACHE.put(key, LEFT_TO_DJANGO)
    elif shape_matches_nothing(shape):
        SHAPE_CACHE.put(key, (None,))
    return result


def _single_hit(self, connection, sql, prefix_exprs):
    """The cached-SQL path shared by count()/exists(): re-derive the where
    params and run the SINGLE tail. None on a provably-empty where;
    UNEXTRACTABLE when a prefix literal can't be reproduced."""
    prefix = prefix_params(prefix_exprs, connection)
    if prefix is UNEXTRACTABLE:
        return UNEXTRACTABLE
    compiler = self.query.get_compiler(using=self.db)
    try:
        params = prefix + extract_params(
            compiler, self.query.where, self.query.group_by is not None
        )
    except EmptyResultSet:
        return None
    return fetch_one(connection, sql, params)


def single_key(model, db, kind, shape):
    """The SHAPE_CACHE key mint_count()/mint_exists() serve `shape` under."""
    if kind == "count":
        # get_aggregation() clears ordering and limits on the outer query, so
        # only positions 0..7 (select/deferred/aliases/where) shape the SQL;
        # the join conditions (13) do - the where and the alias names alone don't tell
        # parent (parent_id = T2.id) from children (id = T2.parent_id) on a self-relation -
        # and so do annotations/group_by (14:16): annotate(Count).count() wraps a GROUP BY
        # subquery where a plain count() does not.
        return (model, db, "count", shape[:8] + shape[13:16])
    # exists() clears ordering but keeps low_mark and clamps high_mark to 1
    # (min), so the source limits stay in the key; joins and annotations/group_by
    # (13:16) shape the emitted SQL too.
    return (model, db, "exists", shape[:8] + shape[13:16] + shape[-2:])


@contextlib.contextmanager
def stock_execute():
    """mint_execute_sql() hands every SINGLE query straight to stock in this block: for callers
    that already know the shape can't be served, so it isn't walked again."""
    previous = getattr(QS_CAPTURE, "bypass", False)
    QS_CAPTURE.bypass = True
    try:
        yield
    finally:
        QS_CAPTURE.bypass = previous


def mint_count(self):
    """QuerySet.count() that skips get_aggregation() + as_sql() on cached
    shapes (see the note above)."""
    if MODE.depth:
        return STOCK_COUNT(self)
    if self._result_cache is not None:
        return len(self._result_cache)
    query = self.query
    if query.is_sliced:
        # A sliced count wraps the query in a subquery; its LIMIT params are
        # backend-parametrised and outside the where-only extraction.
        return STOCK_COUNT(self)
    db = self.db
    connection = connections[db]
    shape = query_shape(query, connection)
    # shape[-3] is DISTINCT: it changes count()'s and exists()'s SQL and their keys omit it.
    if shape is None or shape[-3]:
        return STOCK_COUNT(self)
    key = single_key(query.model, db, "count", shape)
    entry = SHAPE_CACHE.get(key)
    if entry is not None:
        if entry is LEFT_TO_DJANGO:
            return STOCK_COUNT(self)
        if entry[0] is None:
            return 0
        val = _single_hit(self, connection, entry[0], ())
        if val is UNEXTRACTABLE:
            return STOCK_COUNT(self)
        # EmptyResultSet can only arise from a value-dependent 'in' becoming
        # empty; the fallthrough matches stock's empty_set_result path
        # (COUNT's empty value is 0).
        return val[0] if val else 0
    return single_capture(self, STOCK_COUNT, key, shape, ())


def mint_exists(self):
    """QuerySet.exists() that skips the exists() clone + as_sql() on cached
    shapes."""
    if MODE.depth:
        return STOCK_EXISTS(self)
    if self._result_cache is not None:
        return bool(self._result_cache)
    query = self.query
    db = self.db
    connection = connections[db]
    shape = query_shape(query, connection)
    # shape[-3] is DISTINCT: it changes count()'s and exists()'s SQL and their keys omit it.
    if shape is None or shape[-3]:
        return STOCK_EXISTS(self)
    key = single_key(query.model, db, "exists", shape)
    entry = SHAPE_CACHE.get(key)
    if entry is not None:
        if entry is LEFT_TO_DJANGO:
            return STOCK_EXISTS(self)
        if entry[0] is None:
            return False
        # The 'a' select of an exists query is Value(1): one literal param,
        # db-prepped by value_params and verified at capture time.
        val = _single_hit(self, connection, entry[0], (Value(1),))
        return STOCK_EXISTS(self) if val is UNEXTRACTABLE else bool(val)
    return single_capture(self, STOCK_EXISTS, key, shape, (Value(1),))
