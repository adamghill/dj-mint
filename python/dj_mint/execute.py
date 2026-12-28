"""Compile, then execute: so dj_mint can inspect the compiled select (and fall
back to stock) before the query runs, without compiling it twice.

Also the per-Query compile cache (`cached_compile`, used by the repeat-`iterator()` path)
and `execute_native`, which hands an executed cursor to the Rust fetch loop.
"""

import contextlib
import copy

from django.core.exceptions import EmptyResultSet
from django.db import DatabaseError, connections
from django.db.models.expressions import Col, Value
from django.db.models.lookups import Lookup
from django.db.models.sql.compiler import cursor_iter
from django.db.models.sql.where import WhereNode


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


def compile_fingerprint(query):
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
        type(query),  # reassigned in place by some libraries (django-tree-queries)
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


class CompileCache(tuple):
    """`query._dj_mint_compile`: (db, fingerprint, detached compiler, compiled).

    It belongs to this process (the compiler holds a live connection), so a pickled or
    deep-copied Query carries None in its place - without needing dj_mint to unpickle."""

    __slots__ = ()

    def __reduce__(self):
        return type(None), ()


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
    if cached is not None and cached[0] == db and cached[1] == compile_fingerprint(query):
        # The cached compiler may have bound another thread's connection
        # wrapper; rebind to the live one for this call.
        compiler = copy.copy(cached[2])
        compiler.connection = connections[db]
        return compiler, cached[3]
    compiler = query.get_compiler(using=db)
    compiled = compile_query(compiler)
    if compiled is not None and not query.extra:
        # Detached: the real compiler points back at `query`, so storing it here would make a
        # Query <-> compiler reference cycle that only the cyclic GC could free (Django's own
        # test_select_related_memory_leak asserts a query leaves no cyclic garbage).
        query._dj_mint_compile = CompileCache(
            (db, compile_fingerprint(query), detach_compiler(compiler), compiled)
        )
    return compiler, compiled


def execute_native(compiler, compiled, chunked_fetch, chunk_size):
    """(cursor, chunk_size, sentinel, col_count) for a native fetch_*() call.

    Executes `compiled` with execute_sql()'s cursor handling (including the
    chunked_cursor() choice when chunked_fetch); the native function then owns
    the fetchmany loop and the cursor close, mirroring cursor_iter(). The
    iterable's lazy chunked-read path still uses execute_compiled() - chunked
    here is only for reads that materialise fully anyway (like _fetch_all()).
    """
    return execute_rows(
        compiler.connection,
        compiled,
        chunked_fetch,
        chunk_size,
        compiler.col_count if compiler.has_extra_select else None,
    )


def execute_rows(connection, compiled, chunked_fetch, chunk_size, col_count):
    """execute_native() given the three things it reads from a compiler: the lazy hit path keeps
    them (the thread's connection, col_count) without copying a shared, detached compiler."""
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
    return cursor, chunk_size, connection.features.empty_fetchmany_value, col_count


# --- detached compilers: what a process-wide cache may keep -------------------------------------
#
# A cache entry is shared by every query of its shape, so it outlives the request that created
# it. Keeping that request's SQLCompiler keeps its Query, whose where tree, annotations and
# select params hold the request's literal values (emails, ids, a 100k-element `pk__in` list)
# for the life of the process. detach_compiler() keeps exactly what later hits read - the select
# layout, klass_info, annotation_col_map, col_count, alias bookkeeping and the connection - and
# none of the values. (The plan layer and param re-derivation only ever read those: parameters
# are re-derived from the *current* query's expressions on every hit.)

_NO_ARGS = ((), {})


def _scrub(expr):
    """A copy of an expression tree without literal values: `Value.value` and direct lookup rhs
    become None; structure and output fields (all the plan layer reads) are kept."""
    if type(expr) is Col:
        # A column reference holds no literal (alias, target field, output field) and no
        # reference back to its Query: keep it as is. Most select entries are Cols, and copying
        # each was most of a shape miss's detach_compiler() cost.
        return expr
    if expr is None or not hasattr(expr, "get_source_expressions"):
        return expr
    clone = copy.copy(expr)
    # deconstructible() records the constructor args (the literals!) and identity caches them.
    clone.__dict__.pop("identity", None)
    if "_constructor_args" in clone.__dict__:
        clone._constructor_args = _NO_ARGS
    if isinstance(expr, Value):
        clone.value = None
        return clone
    if isinstance(expr, Lookup):
        direct = expr.rhs_is_direct_value()
        sources = [expr.lhs] if direct else [expr.lhs, expr.rhs]
        if direct:
            clone.rhs = None
    else:
        sources = expr.get_source_expressions()
    with contextlib.suppress(NotImplementedError, TypeError, ValueError):  # leaf: nothing to set
        clone.set_source_expressions([_scrub(s) for s in sources])
    return clone


def detach_compiler(compiler):
    """A copy of `compiler` that is safe to keep in a global cache (see above)."""
    detached = copy.copy(compiler)
    query = copy.copy(compiler.query)
    query.where = WhereNode()
    query.annotations = {name: _scrub(expr) for name, expr in query.annotations.items()}
    query.select = tuple(_scrub(expr) for expr in query.select)
    query.values_select = tuple(query.values_select)
    group_by = query.group_by
    if isinstance(group_by, tuple):
        query.group_by = tuple(_scrub(expr) for expr in group_by)
    for cache_attr in ("_annotation_select_cache", "_extra_select_cache"):
        if hasattr(query, cache_attr):
            setattr(query, cache_attr, None)
    query.__dict__.pop("_dj_mint_compile", None)
    detached.query = query
    detached.select = [
        (_scrub(expr), (sql, ()), alias) for expr, (sql, _p), alias in compiler.select
    ]
    detached.where = detached.having = detached.qualify = None
    if getattr(compiler, "order_by", None):
        detached.order_by = [
            (_scrub(expr), (sql, (), is_ref)) for expr, (sql, _p, is_ref) in compiler.order_by
        ]
    detached.group_by = None
    return detached
