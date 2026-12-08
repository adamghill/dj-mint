"""Compile, then execute: so dj_mint can inspect the compiled select (and fall
back to stock) before the query runs, without compiling it twice."""

from django.core.exceptions import EmptyResultSet
from django.db import DatabaseError
from django.db.models.sql.compiler import cursor_iter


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
        cursor.execute(*compiled)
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
        return cached[2], cached[3]
    compiler = query.get_compiler(using=db)
    compiled = compile_query(compiler)
    if compiled is not None and not query.extra:
        query._dj_mint_compile = (db, _compile_fingerprint(query), compiler, compiled)
    return compiler, compiled


def _rel_sig(select_related):
    """(field_name, children) fingerprint for a select_related dict."""
    return tuple(
        sorted(
            (name, _rel_sig(sub) if isinstance(sub, dict) else sub)
            for name, sub in select_related.items()
        )
    )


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
        cursor.execute(*compiled)
    except Exception as e:
        # Might fail for server-side cursors (e.g. connection closed)
        try:
            cursor.close()
        except DatabaseError:
            raise e from None
        raise
    col_count = compiler.col_count if compiler.has_extra_select else None
    return cursor, chunk_size, connection.features.empty_fetchmany_value, col_count
