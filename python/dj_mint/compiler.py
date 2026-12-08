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
