"""Compiling a query once for both validation and execution."""


def setup_query_once(compiler):
    """Run compiler.setup_query() now, and skip the identical re-run in execute_sql().

    dj_mint needs compiler.select/klass_info before executing, to validate the
    query and build its spec. Django's as_sql() then runs setup_query() again
    via pre_sql_setup(), and get_select() is the costliest part of compiling a
    select_related() query; nothing dj_mint does in between can change its
    result. Only the plain call is skipped: with_col_aliases=True (combinators,
    subqueries) still runs Django's setup.
    """
    compiler.setup_query()
    setup_query = compiler.setup_query

    def setup_query_again(with_col_aliases=False):
        if with_col_aliases:
            setup_query(with_col_aliases=True)

    compiler.setup_query = setup_query_again
