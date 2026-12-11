"""Compile, then execute: so dj_mint can inspect the compiled select (and fall
back to stock) before the query runs, without compiling it twice."""

import copy
import threading

from django.core.exceptions import EmptyResultSet
from django.core.signals import setting_changed
from django.db import DatabaseError, connections
from django.db.models.aggregates import Aggregate
from django.db.models.expressions import Col, Star, Value
from django.db.models.lookups import In, IntegerFieldOverflow, IsNull, Lookup
from django.db.models.sql.compiler import (
    GET_ITERATOR_CHUNK_SIZE,
    MULTI,
    SINGLE,
    SQLCompiler,
    cursor_iter,
)
from django.db.models.sql.where import WhereNode
from django.utils.datastructures import OrderedSet


def compile_query(compiler):
    """compiler.as_sql(), which fills compiler.select/klass_info/annotation_col_map
    exactly as execute_sql() would, and leaves the Query as it found it.

    Returns (sql, params), or None when the query can't match any rows.
    """
    try:
        sql, params = compiler.as_sql()
    except EmptyResultSet:
        return None
    return (sql, params) if sql else None


def execute_compiled(compiler, compiled, chunked_fetch, chunk_size):
    """compiler.execute_sql() (multiple rows) for SQL from compile_query().

    Mirrors Django's cursor handling so results, fetch timing and cursor
    lifetime are identical; it only skips the second as_sql().
    """
    connection = compiler.connection
    cursor = connection.chunked_cursor() if chunked_fetch else connection.cursor()
    try:
        # as_sql() hands back tuple params; keep that convention so captured
        # query args (assertNumQueries, debug_sql) read identically.
        cursor.execute(compiled[0], tuple(compiled[1]))
    except Exception as e:
        # Might fail for server-side cursors (e.g. connection closed)
        try:
            cursor.close()
        except DatabaseError:
            raise e from None
        raise
    result = cursor_iter(
        cursor,
        connection.features.empty_fetchmany_value,
        compiler.col_count if compiler.has_extra_select else None,
        chunk_size,
    )
    if not chunked_fetch or not connection.features.can_use_chunked_reads:
        # Like execute_sql(): non-chunked reads are fully fetched up front.
        return list(result)
    return result


# --- per-query compile cache -----------------------------------------------------
#
# iterator() is the one evaluation that re-runs as_sql() on an already-used
# Query object (list() re-reads _result_cache instead), so only the chunked
# path pays the fingerprint. The cache lives on the Query object itself:
# queryset clones get fresh Queries, so an entry can never outlive its
# query, and reusing the stored (compiler, compiled) pair skips get_compiler
# + as_sql entirely on repeat evaluations.


def _compile_fingerprint(query):
    """Snapshot of every Query attribute as_sql() can observe through a public
    mutation API. A fingerprint miss just costs a recompile; a missed
    mutation would serve stale SQL, so fingerprint anything in doubt.

    Rules: containers get structural snapshots (never a live reference to
    something mutated in place); expression objects get ids (public APIs
    replace or append expressions, they don't mutate their internals - and
    params ride along by reference either way); plain values are compared
    directly. join_type/filtered_relation on Join objects ARE mutated in
    place (promote_joins, add_filtered_relation), so their values are
    captured.

    Derived attrs are skipped, not read: base_table is a cached_property
    whose value is determined by alias_map - and reading it before the first
    join exists caches None, which breaks the very compile this protects.
    has_select_fields/is_sliced/annotation_select are properties derived
    from fingerprinted inputs (selected, limits, annotations+mask)."""
    where = query.where
    combined = getattr(query, "combined_queries", getattr(query, "combinator_queries", ()))
    external = getattr(query, "external_aliases", ())
    return (
        # where/having: top-level children + connector/negated (combine()
        # rebinds children; nested-node mutation isn't reachable publicly)
        id(where),
        where.connector,
        where.negated,
        tuple(map(id, where.children)),
        id(getattr(query, "having", None)),  # pre-3.2 Django only
        # joins (alias_map content determines base_table too)
        query.alias_prefix,
        tuple(
            (alias, id(j), j.join_type, id(j.filtered_relation))
            for alias, j in query.alias_map.items()
        ),
        tuple(sorted(query.alias_refcount.items())),
        frozenset(query.used_aliases),
        tuple(sorted(external.items())) if isinstance(external, dict) else frozenset(external),
        tuple((t, tuple(a)) for t, a in query.table_map.items()),
        tuple(map(id, getattr(query, "_lookup_joins", ()))),
        query.alias_cols,
        # select columns
        query.default_cols,
        tuple(map(id, query.select)),
        tuple(map(id, query.values_select)),
        None if query.selected is None else frozenset(query.selected),
        tuple((k, id(v)) for k, v in query.annotations.items()),
        query.annotation_select_mask,
        query.select_related
        if type(query.select_related) is not dict
        else _rel_sig(query.select_related),
        query.deferred_loading,
        # grouping/ordering
        query.group_by
        if type(query.group_by) is bool or query.group_by is None
        else tuple(map(id, query.group_by)),
        tuple(map(id, query.order_by)),
        bool(query.extra),
        getattr(query, "extra_select_mask", None),
        tuple(map(id, query.extra_order_by)),
        query.distinct,
        query.distinct_fields,
        query.default_ordering,
        query.standard_ordering,
        # Meta.ordering is applied at compile time (not stored on the
        # query): mutating Model._meta.ordering changes the SQL.
        tuple(getattr(query.get_meta(), "ordering", None) or ()),
        # for update / returning
        query.select_for_update,
        query.select_for_update_nowait,
        query.select_for_update_skip_locked,
        query.select_for_update_of,
        getattr(query, "select_for_no_key_update", False),
        getattr(query, "set_returning", False),
        # limits / combinators / flags
        query.low_mark,
        query.high_mark,
        query.combinator,
        query.combinator_all,
        tuple(map(id, combined)),
        query.max_depth,
        query.filter_is_sticky,
        query.subquery,
        query.subq_aliases,
        tuple((k, id(v)) for k, v in getattr(query, "_filtered_relations", {}).items()),
        id(getattr(query, "explain_info", None)),
        id(getattr(query, "_subq_context", None)),
    )


def _rel_sig(select_related):
    """(field_name, children) fingerprint for a select_related dict."""
    return tuple(
        sorted(
            (name, _rel_sig(sub) if isinstance(sub, dict) else sub)
            for name, sub in select_related.items()
        )
    )


def cached_compile(query, db):
    """compile_query() cached on the Query object, for the iterator() path.

    iterator() recompiles on every call (no _result_cache); on a repeat with
    an unchanged query this returns the stored compiler (select/klass_info
    already populated) and compiled SQL, skipping get_compiler + as_sql.
    The fingerprint is taken after compiling: as_sql() itself mutates the
    query (select_related joins are built lazily inside get_select()), so
    the stored value is "the query state this SQL was produced from", which
    is what the next call compares against. extra() queries aren't cached:
    the extra dict's nested mutation is out of fingerprint scope.
    """
    cached = getattr(query, "_dj_mint_compile", None)
    if cached is not None and cached[0] == db and cached[1] == _compile_fingerprint(query):
        # The cached compiler may have bound another thread's connection
        # wrapper; rebind to the live one for this call.
        compiler = copy.copy(cached[2])
        compiler.connection = connections[db]
        return compiler, cached[3]
    compiler = query.get_compiler(using=db)
    compiled = compile_query(compiler)
    if compiled is not None and not query.extra:
        query._dj_mint_compile = (db, _compile_fingerprint(query), compiler, compiled)
    return compiler, compiled


def execute_native(compiler, compiled, chunked_fetch, chunk_size):
    """(cursor, chunk_size, sentinel, col_count) for a native fetch_*() call.

    Executes `compiled` with execute_sql()'s cursor handling (including the
    chunked_cursor() choice when chunked_fetch); the native function then owns
    the fetchmany loop and the cursor close, mirroring cursor_iter(). The
    iterable's lazy chunked-read path still uses execute_compiled() - chunked
    here is only for reads that materialise fully anyway (like _fetch_all()).
    """
    connection = compiler.connection
    cursor = connection.chunked_cursor() if chunked_fetch else connection.cursor()
    try:
        # as_sql() hands back tuple params; keep that convention so captured
        # query args (assertNumQueries, debug_sql) read identically.
        cursor.execute(compiled[0], tuple(compiled[1]))
    except Exception as e:
        # Might fail for server-side cursors (e.g. connection closed)
        try:
            cursor.close()
        except DatabaseError:
            raise e from None
        raise
    col_count = compiler.col_count if compiler.has_extra_select else None
    return cursor, chunk_size, connection.features.empty_fetchmany_value, col_count


# --- shape-keyed compiled-SQL cache -------------------------------------------
#
# cached_compile() above reuses SQL for the same Query object (repeat
# iterator()); this cache reuses it across DIFFERENT queryset objects of the
# same shape - the common per-request pattern: `Model.objects.filter(x=n)`
# builds a fresh Query each call but produces identical SQL with different
# params. So the key is structural (model + leaf structure + ordering +
# limits + selected columns, never object ids), and params are re-derived
# per hit by the same process_rhs() calls as_sql() makes.
#
# Safety: a shape only enters the cache when (a) it survives the whitelist
# (single-table concrete-field lookups, no joins/annotations/extra/etc.) and
# (b) the extracted params equal Django's own params, value by value and type
# by type (same_values()). A mismatch marks the shape LEFT_TO_DJANGO forever:
# a wrong guess can never serve wrong SQL, it just stops caching. The idea is
# the same as djox's fast lane (djox._fast_lane.statements), applied to an
# already-built Query rather than a deferred query note.

_LEFT_TO_DJANGO = "left to django"
_MAX_SHAPES = 2000
_SHAPE_CACHE = {}


def _dfs_leaves(node):
    """Every Lookup in the where tree, in the order compile() visits them."""
    for child in node.children:
        if isinstance(child, WhereNode):
            yield from _dfs_leaves(child)
        else:
            yield child


def _leaf_sig(leaf, base_table, connection):
    """(class, lhs alias, attname, detail) for a whitelist leaf, or None.

    detail holds what, besides class+field, changes the SQL: the deduplicated
    count for `in` (`IN (%s,%s)` varies by count), the rhs for `isnull`
    (IS NULL vs IS NOT NULL) and for booleans (some versions write
    `WHERE "flag"` with no param at all).
    """
    if (
        not isinstance(leaf, Lookup)
        or leaf.bilateral_transforms
        or not leaf.rhs_is_direct_value()
        or not isinstance(leaf.lhs, Col)
    ):
        return None
    rhs = leaf.rhs
    if isinstance(leaf, IsNull):
        detail = ("isnull", rhs)
    elif isinstance(leaf, In):
        try:
            deduped = OrderedSet(rhs)
            deduped.discard(None)
        except TypeError:
            return None  # unhashable values: Django keeps duplicates
        detail = ("in", len(deduped))
    elif isinstance(rhs, bool):
        detail = ("bool", rhs)
    else:
        detail = None
    if issubclass(type(leaf), IntegerFieldOverflow):
        # Integer lookups answer out-of-range values without SQL (an
        # EmptyResultSet or a tautology) - inside get_db_prep_lookup(), at
        # COMPILE time. Their shape would otherwise collide with the in-range
        # queries that share it: bail to Django instead.
        field = leaf.lhs.output_field
        field = getattr(field, "target_field", None) or field
        smallest, largest = connection.ops.integer_field_range(field.get_internal_type())
        values = rhs if isinstance(leaf, In) else (rhs,)
        try:
            for v in values:
                if v is None:
                    continue
                if (smallest is not None and v < smallest) or (largest is not None and v > largest):
                    return None
        except TypeError:
            return None
    return (type(leaf), leaf.lhs.alias, leaf.lhs.target.attname, detail)


def _where_sig(node, base_table, connection):
    """(connector, negated, child sigs) for a where tree, or None to bail."""
    if not isinstance(node, WhereNode):
        return None
    sigs = []
    for child in node.children:
        if isinstance(child, WhereNode):
            sig = _where_sig(child, base_table, connection)
        else:
            sig = _leaf_sig(child, base_table, connection)
        if sig is None:
            return None
        sigs.append(sig)
    return (node.connector, node.negated, tuple(sigs))


def _sr_sig(select_related):
    """Hashable fingerprint of query.select_related: nested dict of relation
    names, or False/True for none/all."""
    if isinstance(select_related, dict):
        return tuple(sorted((name, _sr_sig(sub)) for name, sub in select_related.items()))
    return select_related


def _join_spec(query):
    """(alias, parent_alias, join_type, join_cols) per alias_map entry - the
    JOIN conditions distinguish same-table-different-column joins
    (poll__x vs related_poll__x) that alias-name lists alone collide on."""
    return tuple(
        (
            alias,
            getattr(join, "parent_alias", None),
            getattr(join, "join_type", None),
            tuple(getattr(join, "join_cols", ()) or ()),
        )
        for alias, join in query.alias_map.items()
    )


def _query_shape(query, connection):
    """The structural fingerprint of a cacheable query, or None to compile
    normally. Everything not covered by the key is required to be absent:
    annotations, extra, combinators, DISTINCT/GROUP BY, FOR UPDATE,
    subquery/prefetch internals. Joins - from select_related or lookups
    spanning relations - are covered by the key itself: leaf sigs carry
    their resolved lhs alias, and _lookup_joins/used_aliases/alias_map/sig
    of select_related pin down the join structure.
    """
    if (
        query.annotations
        or query.annotation_select_mask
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
        or getattr(query, "_filtered_relations", None)
        or getattr(query, "explain_info", None)
    ):
        return None
    base_table = query.model._meta.db_table
    # alias_map may list tables that were joined for bookkeeping but never
    # Extra aliases are lookup-join bookkeeping only (filter(author_id=1)
    # records the FK's table without emitting a JOIN); any other origin -
    # a join Django built on its own initiative - is out of scope.
    if set(query.alias_map) - {base_table} - set(getattr(query, "_lookup_joins", ())):
        return None
    where = _where_sig(query.where, base_table, connection)
    if where is None:
        return None
    # values()/values_list() put their columns in select; anything not a
    # base-table column is out of the whitelist's understanding.
    for expr in query.select:
        if not isinstance(expr, Col) or expr.alias != base_table:
            return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    return (
        query.default_cols,
        tuple(query.values_select),
        tuple(query.selected) if query.selected is not None else None,
        (frozenset(query.deferred_loading[0]), query.deferred_loading[1]),
        tuple(getattr(query, "_lookup_joins", ())),
        frozenset(query.used_aliases),
        frozenset(query.external_aliases),
        where,
        tuple(query.order_by),
        # Meta.ordering is applied at compile time (not stored on the query),
        # so it has to be part of the key: mutating Model._meta.ordering
        # changes the SQL without touching order_by/default_ordering.
        tuple(getattr(query.get_meta(), "ordering", None) or ()),
        query.default_ordering,
        query.standard_ordering,
        _sr_sig(query.select_related),
        _join_spec(query),
        # low/high stay last: _shape_matches_nothing() reads shape[-2:].
        query.low_mark,
        query.high_mark,
    )


def _extract_params(compiler, where):
    """The params as_sql() would produce for a whitelist where-tree: each
    leaf's process_rhs() (the very call as_sql() makes), except IsNull, whose
    rhs lands in the SQL text rather than the params."""
    connection = compiler.connection
    params = []
    for leaf in _dfs_leaves(where):
        if isinstance(leaf, IsNull):
            continue
        _, ps = leaf.process_rhs(compiler, connection)
        params.extend(ps)
    return params


def _shape_matches_nothing(shape):
    """Whether the shape itself proves the query returns no rows: an `in` with
    no values or a [n:n] slice - the only provable cases, so a value-dependent
    EmptyResultSet can never be cached against a shape it shares."""
    low_high = shape[-2:]  # low_mark, high_mark
    if low_high[1] is not None and low_high[0] == low_high[1]:
        return True
    return any(sig[3] == ("in", 0) for sig in _sig_leaves(shape[7]))


def _sig_leaves(sig):
    """Leaf sigs within a where sig tree."""
    for child in sig[2]:
        if child[0] in ("AND", "OR"):  # nested WhereNode sig: (connector, negated, sigs)
            yield from _sig_leaves(child)
        else:
            yield child


def same_values(first, second):
    """Whether two param lists are equal, value by value and type by type
    (`True == 1` in Python, but they are not the same parameter)."""
    if len(first) != len(second):
        return False
    return all(type(a) is type(b) and a == b for a, b in zip(first, second, strict=True))


def shaped_compile(query, db):
    """(compiler, compiled) for a whitelist-shape query, or None to compile
    normally.

    On a shape miss the query is compiled once with the regular pipeline and
    (compiler, sql) cached against the shape; the compiler rides along
    because as_sql() fills select/klass_info/col_count on it and the plan
    layer needs those. Before a shape is trusted, the extracted params are
    compared to Django's own (same_values()): a mismatch - a lookup that
    transforms its rhs, a backend quirk - marks the shape LEFT_TO_DJANGO and
    every later query of it compiles normally. Only provably-empty results
    (in=[], [n:n]) cache a None compiled; a value-dependent empty answer can
    never be served to a different value.
    """
    connection = connections[db]
    shape = _query_shape(query, connection)
    if shape is None:
        return None
    key = (query.model, db, shape)
    entry = _SHAPE_CACHE.get(key)
    if entry is _LEFT_TO_DJANGO:
        return None
    if entry is not None:
        compiler, sql = entry
        if sql is None:
            return compiler, None
        # The cached compiler bound the connection of whichever context
        # compiled the shape; give the caller's copy the live thread-local
        # wrapper that a fresh get_compiler(using=db) would bind.
        compiler = copy.copy(compiler)
        compiler.connection = connection
        # setup_query() joins the base table as as_sql()'s first side
        # effect; a hit must leave the query's alias bookkeeping in the
        # same state (alias_map/alias_refcount are read by later filters,
        # clones and whitebox users like len(qs.query.alias_map)).
        if all(query.alias_refcount[a] == 0 for a in query.alias_map):
            query.get_initial_alias()
        try:
            params = _extract_params(compiler, query.where)
        except EmptyResultSet:
            return compiler, None
        return compiler, (sql, tuple(params))
    compiler = query.get_compiler(using=db)
    compiled = compile_query(compiler)
    if len(_SHAPE_CACHE) >= _MAX_SHAPES:
        _SHAPE_CACHE.clear()
    if compiled is None:
        if _shape_matches_nothing(shape):
            _SHAPE_CACHE[key] = (compiler, None)
        return compiler, None
    sql, params = compiled
    try:
        extracted = _extract_params(compiler, query.where)
    except EmptyResultSet:
        extracted = None
    if extracted is not None and same_values(params, extracted):
        _SHAPE_CACHE[key] = (compiler, sql)
    else:
        _SHAPE_CACHE[key] = _LEFT_TO_DJANGO
    return compiler, compiled


def _forget_shapes(**_details):
    """Drop every cached statement when test settings change: SQL or field
    preparation can change with them."""
    _SHAPE_CACHE.clear()


setting_changed.connect(_forget_shapes)


# --- single-row queries: count(), exists(), aggregate() ------------------------

# count()/exists()/aggregate() funnel through compiler.execute_sql(SINGLE);
# the same shape-cache machinery lets repeated calls skip as_sql(). The
# whitelist is narrower than the row path's: the select must be made of
# Value literals and parameter-free Aggregates on base-table columns, and
# alias_map must be exactly the base table (AggregateQuery wrappers for
# sliced/distinct counts carry none or extra aliases).


def _agg_expr_sig(expr, base_table):
    """Sig for one annotation_select expression of a SINGLE query, or None."""
    if isinstance(expr, Value):
        # The value lands in params (SELECT %s AS "a"), not the SQL.
        return ("value",)
    if isinstance(expr, Col):
        if expr.alias != base_table:
            return None
        return ("col", expr.target.attname)
    if isinstance(expr, Aggregate):
        srcs = expr.get_source_expressions()
        # source_expressions is (source, filter, order_by); only a bare
        # column/star/value source is understood - filtered or ordered
        # aggregates contribute SQL (and params) outside this whitelist.
        if len(srcs) != 3 or srcs[1] is not None or srcs[2] is not None:
            return None
        if getattr(expr, "extra", None):
            return None
        # default= contributes COALESCE SQL + params outside the model.
        if getattr(expr, "default", None) is not None:
            return None
        src = srcs[0]
        if isinstance(src, Col):
            if src.alias != base_table:
                return None
            src_sig = ("col", src.target.attname)
        elif isinstance(src, Star):
            src_sig = ("star",)
        elif isinstance(src, Value):
            src_sig = ("value",)
        else:
            return None
        # repr distinguishes per-instance kwargs that change the emitted SQL
        # (StdDev(sample=...), distinct=, ...) but aren't part of src_sig.
        return (type(expr), src_sig, getattr(expr, "distinct", False), repr(expr))
    return None


def _single_shape(query, connection):
    """Structural fingerprint of a cacheable execute_sql(SINGLE) query."""
    if (
        query.model is None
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
    # Same allowance as _query_shape: bookkeeping-only joined tables are OK
    # (their leafs' lhs still must resolve to the base table). An empty
    # alias_map means no joins were ever resolved - the base table only
    # appears during as_sql().
    if set(query.alias_map) - {base_table} - set(getattr(query, "_lookup_joins", ())):
        return None
    where = _where_sig(query.where, base_table, connection)
    if where is None:
        return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    select_sig = []
    for alias, expr in query.annotation_select.items():
        sig = _agg_expr_sig(expr, base_table)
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
        where,  # index 7: _shape_matches_nothing() reads it there
        query.standard_ordering,
        _join_spec(query),
        query.low_mark,
        query.high_mark,
    )


_UNEXTRACTABLE = object()


def _value_params(expr, connection):
    """Value.as_sql()'s param contribution: the db-prepped literal (or none
    for NULL literals). _UNEXTRACTABLE when a field placeholder supersedes."""
    val = expr.value
    field = expr._output_field_or_none
    if field is not None:
        prep = field.get_db_prep_save if expr.for_save else field.get_db_prep_value
        val = prep(val, connection=connection)
        if hasattr(field, "get_placeholder_sql"):
            return _UNEXTRACTABLE
    if val is None:
        return ()
    return (val,)


def _single_params(compiler, query):
    """Params as_sql() would emit: select-clause Value literals first, then
    the where tree's process_rhs() params."""
    params = []
    for expr in query.annotation_select.values():
        if isinstance(expr, Value):
            expr_params = _value_params(expr, compiler.connection)
        elif isinstance(expr, Aggregate):
            src = expr.get_source_expressions()[0]
            expr_params = _value_params(src, compiler.connection) if isinstance(src, Value) else ()
        else:
            expr_params = ()
        if expr_params is _UNEXTRACTABLE:
            return _UNEXTRACTABLE
        params.extend(expr_params)
    params.extend(_extract_params(compiler, query.where))
    return params


_STOCK_EXECUTE_SQL = SQLCompiler.execute_sql

# Set by mint_count()/mint_exists() while delegating a shape miss to the
# stock path: the compiled (sql, params) the SINGLE query actually ran is
# captured here so the source-query-keyed entry can store Django's own SQL.
_QS_CAPTURE = threading.local()


def mint_execute_sql(
    self, result_type=MULTI, chunked_fetch=False, chunk_size=GET_ITERATOR_CHUNK_SIZE
):
    """SQLCompiler.execute_sql that serves cacheable SINGLE reads (count(),
    exists(), aggregate()) from the shape cache, skipping as_sql().

    Everything else - MULTI row reads, chunked iterators, ROW_COUNT writes,
    cursor passthroughs - is handed to the stock method untouched.
    """
    if result_type != SINGLE or chunked_fetch:
        return _STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
    query = self.query
    shape = _single_shape(query, self.connection)
    if shape is None:
        return _STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
    key = (query.model, self.using, "single", shape)
    entry = _SHAPE_CACHE.get(key)
    if entry is _LEFT_TO_DJANGO:
        return _STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
    if entry is not None:
        sql, col_count = entry
        if sql is None:
            return None
        try:
            params = _single_params(self, query)
        except EmptyResultSet:
            return None
        if params is _UNEXTRACTABLE:
            return _STOCK_EXECUTE_SQL(self, result_type, chunked_fetch, chunk_size)
        self.col_count = col_count
    else:
        try:
            sql, params = self.as_sql()
            if not sql:
                raise EmptyResultSet
        except EmptyResultSet:
            # A provably-empty shape (in=[], [n:n]) can cache the empty
            # answer; a value-dependent one must not (a same-shape in-range
            # query would wrongly inherit it).
            if _shape_matches_nothing(shape):
                _SHAPE_CACHE[key] = (None, None)
            return None
        try:
            extracted = _single_params(self, query)
        except EmptyResultSet:
            extracted = None
        if (
            extracted is not None
            and extracted is not _UNEXTRACTABLE
            and same_values(list(params), extracted)
        ):
            if len(_SHAPE_CACHE) >= _MAX_SHAPES:
                _SHAPE_CACHE.clear()
            _SHAPE_CACHE[key] = (sql, self.col_count)
        else:
            _SHAPE_CACHE[key] = _LEFT_TO_DJANGO
    # execute_sql()'s SINGLE tail, unchanged.
    cap = getattr(_QS_CAPTURE, "current", None)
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
