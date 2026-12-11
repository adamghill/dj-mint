"""Compile, then execute: so dj_mint can inspect the compiled select (and fall
back to stock) before the query runs, without compiling it twice."""

import copy
import threading

from django.core.exceptions import EmptyResultSet, FieldError
from django.core.signals import setting_changed
from django.db import DatabaseError, connections
from django.db.models.aggregates import Aggregate
from django.db.models.expressions import (
    Case,
    Col,
    CombinedExpression,
    ExpressionWrapper,
    NegatedExpression,
    OrderBy,
    OrderByList,
    Star,
    Value,
    When,
)
from django.db.models.lookups import In, IntegerFieldOverflow, IsNull, Lookup, Transform
from django.db.models.sql.compiler import (
    GET_ITERATOR_CHUNK_SIZE,
    MULTI,
    SINGLE,
    SQLCompiler,
    cursor_iter,
)
from django.db.models.sql.datastructures import BaseTable, Join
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
# (concrete-field lookups, plain joins and whitelisted annotation_select
# exprs; no extra/combinators/subquery internals/etc.) and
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


def _lhs_sig(lhs):
    """Structural fingerprint of a leaf lhs: (alias, attname) for a Col,
    (class, lookup_name, inner_sig) for transforms - the same lhs expression
    Django would build for the same field/transform chain."""
    if isinstance(lhs, Col):
        return (lhs.alias, lhs.target.attname)
    if isinstance(lhs, Transform):
        inner = _lhs_sig(lhs.lhs)
        if inner is None:
            return None
        # A transform with a custom __init__ can take constructor args that
        # change the emitted SQL under an unchanged class+lookup_name
        # (Trunc's kind/tzinfo, Extract's tzinfo) - identity captures them.
        extra = None
        if type(lhs).__init__ is not Transform.__init__:
            try:
                extra = lhs.identity
                hash(extra)
            except (AttributeError, TypeError):
                return None
        return (type(lhs), getattr(lhs, "lookup_name", None), inner, extra)
    return None


_BAD_DETAIL = object()


def _lookup_detail(lookup_cls, output_field, rhs, connection):
    """The value-dependent tail of a leaf signature - shared by _leaf_sig()
    (real leafs) and lazy.py's _spec_detail (leaf specs), so both compute
    the same detail from (class, lhs output_field, rhs) without needing a
    constructed leaf. _BAD_DETAIL when the rhs can't be fingerprinted.

    detail holds what, besides class+field, changes the SQL: the deduplicated
    count for `in` (`IN (%s,%s)` varies by count), the rhs for `isnull`
    (IS NULL vs IS NOT NULL) and for booleans (some versions write
    `WHERE "flag"` with no param at all).
    """
    if issubclass(lookup_cls, IsNull):
        detail = ("isnull", rhs)
    elif issubclass(lookup_cls, In):
        try:
            deduped = OrderedSet(rhs)
            deduped.discard(None)
        except TypeError:
            return _BAD_DETAIL  # unhashable values: Django keeps duplicates
        if any(hasattr(v, "resolve_expression") for v in deduped):
            # A list rhs is "direct" even when its items are expressions
            # (F(), KeyTransform) - those compile into per-item SQL text,
            # not params, so the shape can't fingerprint them.
            return _BAD_DETAIL
        # Value-dependent rhs SQL: KeyTransformIn wraps every param whose
        # adapted form is not 'null'/'true'/'false' in JSON_EXTRACT(), so
        # `in=[True]` and `in=[7]` produce different IN(...) text under the
        # same class+count. Tag each slot by that literal split.
        tags = tuple("lit" if isinstance(v, bool) else "ext" for v in deduped)
        detail = ("in", len(deduped), tags)
    elif isinstance(rhs, (list, tuple)):
        if any(hasattr(v, "resolve_expression") for v in rhs):
            # Expression items compile into per-item SQL text, not params.
            return _BAD_DETAIL
        # Lookups like has_keys emit one clause per rhs item - the arity is
        # part of the SQL text (`has_keys=[a,b]` vs `has_keys=[a]` differ).
        detail = ("seq", len(rhs))
    elif isinstance(rhs, bool):
        detail = ("bool", rhs)
    elif rhs is None:
        # Lookups that keep None as rhs (JSONExact/KeyTransformExact write
        # '= %s' for null but '= JSON_EXTRACT(%s)' for other values) would
        # collide with non-None rhs under the same sig.
        detail = ("none",)
    else:
        detail = None
    if issubclass(lookup_cls, IntegerFieldOverflow):
        # Integer lookups answer out-of-range values without SQL (an
        # EmptyResultSet or a tautology) - inside get_db_prep_lookup(), at
        # COMPILE time. Their shape would otherwise collide with the in-range
        # queries that share it: bail to Django instead.
        field = getattr(output_field, "target_field", None) or output_field
        smallest, largest = connection.ops.integer_field_range(field.get_internal_type())
        values = rhs if issubclass(lookup_cls, In) else (rhs,)
        try:
            for v in values:
                if v is None:
                    continue
                if (smallest is not None and v < smallest) or (largest is not None and v > largest):
                    return _BAD_DETAIL
        except TypeError:
            return _BAD_DETAIL
    return detail


def _leaf_sig(leaf, base_table, connection, alias_map=None):
    """(class, lhs sig, detail) for a whitelist leaf, or None.

    A Col/Transform lhs sigs by column; anything else (a resolved aggregate
    or select-expression lhs - filtering on an annotation lands such leafs
    in the where tree, and the compiler pushes aggregate ones to HAVING)
    sigs through _expr_sig()."""
    if not isinstance(leaf, Lookup) or leaf.bilateral_transforms or not leaf.rhs_is_direct_value():
        return None
    if isinstance(leaf.lhs, (Col, Transform)):
        lhs_sig = _lhs_sig(leaf.lhs)
    else:
        lhs_sig = _expr_sig(leaf.lhs, base_table, alias_map or {}, connection)
    if lhs_sig is None:
        return None
    detail = _lookup_detail(type(leaf), leaf.lhs.output_field, leaf.rhs, connection)
    if detail is _BAD_DETAIL:
        return None
    return (type(leaf), lhs_sig, detail)


def _where_sig(node, base_table, connection, alias_map=None):
    """(connector, negated, child sigs) for a where tree, or None to bail."""
    if not isinstance(node, WhereNode):
        return None
    sigs = []
    for child in node.children:
        if isinstance(child, WhereNode):
            sig = _where_sig(child, base_table, connection, alias_map)
        else:
            sig = _leaf_sig(child, base_table, connection, alias_map)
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
    extra, combinators, DISTINCT, FOR UPDATE, subquery/prefetch internals.
    Joins - from select_related or lookups spanning relations - are covered
    by the key itself: leaf sigs carry their resolved lhs alias, and
    _lookup_joins/used_aliases/alias_map/sig of select_related pin down the
    join structure. Annotations are whitelisted per expression by
    _expr_sig() (Value/Col/Transform/Aggregate/Case/When/combined exprs
    over whitelisted aliases), group_by is sig'd too, and their
    select-clause params are re-derived like the where's.
    """
    if (
        query.extra
        or query.extra_select
        or query.extra_select_mask
        or query.extra_tables
        or query.extra_order_by
        or query.combinator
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
    # Every alias_map entry is fully keyed by _join_spec() below - alias,
    # parent, join type and ON columns. What must stay out is a join whose
    # semantics the key can't see: filtered relations (custom ON clauses)
    # and non-Join/BaseTable entries (subquery machinery).
    for join in query.alias_map.values():
        if not isinstance(join, (BaseTable, Join)) or getattr(join, "filtered_relation", None):
            return None
    where = _where_sig(query.where, base_table, connection, query.alias_map)
    if where is None:
        return None
    # values()/values_list() put their columns in select; each must be a
    # whitelisted select-clause expr (Cols over booked aliases, Values,
    # expression trees _expr_sig() understands).
    for expr in query.select:
        if _expr_sig(expr, base_table, query.alias_map, connection) is None:
            return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    # Selected annotations sig through _expr_sig(). Annotations masked out
    # of annotation_select (annotate().values() subsets) are still keyed:
    # resolved joins live in alias_map and the selected mask is in the key.
    if not set(query.annotation_select) <= set(query.annotations):
        return None
    ann_sig = []
    for alias, expr in query.annotation_select.items():
        sig = _expr_sig(expr, base_table, query.alias_map, connection)
        if sig is None:
            return None
        ann_sig.append((alias, sig))
    if query.selected is not None:
        # Mask entries holding expr objects directly bypass the select and
        # annotation_select loops - sig them too.
        for expr in query.selected.values():
            if not isinstance(expr, (str, int)) and (
                _expr_sig(expr, base_table, query.alias_map, connection) is None
            ):
                return None
    # group_by: True = all select cols (aggregates), a tuple of exprs
    # (values().annotate()), None/empty = no grouping.
    group_by = query.group_by
    if group_by is True:
        group_sig = True
    elif not group_by:
        group_sig = None
    elif isinstance(group_by, tuple):
        group_sig = tuple(
            _expr_sig(expr, base_table, query.alias_map, connection) for expr in group_by
        )
        if any(sig is None for sig in group_sig):
            return None
    else:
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
        tuple(ann_sig),
        group_sig,
        # low/high stay last: _shape_matches_nothing() reads shape[-2:].
        query.low_mark,
        query.high_mark,
    )


def _extract_params(compiler, where, must_group_by=False):
    """The params as_sql() produces for a whitelist where-tree: compile each
    leaf and take its whole param tuple. Compiling the leaf - not lhs and
    rhs separately - is what reproduces lookups whose as_sql() restructures
    the pieces (YearExact compiles lhs.lhs and skips its own transform, a
    JSON IsNull folds the rhs into the SQL text).

    When the tree mixes aggregates in, as_sql() splits it first: WHERE
    parts emit before HAVING parts before QUALIFY parts, whatever the DFS
    order was. split_having_qualify() gives the same partition (the split
    is deterministic per tree shape, which the sig covers)."""
    params = []
    if where.contains_aggregate or where.contains_over_clause:
        parts = where.split_having_qualify(must_group_by=must_group_by)
    else:
        parts = (where, None, None)
    for part in parts:
        if part is None:
            continue
        for leaf in _dfs_leaves(part):
            _, ps = compiler.compile(leaf)
            params.extend(ps)
    return params


def _select_exprs(query):
    """Select-clause exprs in get_select() emission order.

    With no mask: query.select then annotation_select. With a `selected`
    mask (values()/annotate()): mask order, where each entry names an
    annotation (str), indexes the column list (int), or holds an expr.
    Default columns are always param-free Cols, so int refs only matter
    when query.select carries the column list."""
    if query.selected is None:
        return [*query.select, *query.annotation_select.values()]
    exprs = []
    for expr in query.selected.values():
        if isinstance(expr, str):
            exprs.append(query.annotations[expr])
        elif isinstance(expr, int):
            if not query.default_cols:
                exprs.append(query.select[expr])
        else:
            exprs.append(expr)
    return exprs


def _select_params(compiler, query):
    """Params the SELECT clause emits before WHERE's, in get_select() order.

    Whitelisted select exprs contribute params (Value literals, aggregate
    FILTER clauses, expression trees containing Values); plain model and
    values() columns are Cols. Compiling each expr - not just Value -
    reproduces lookups that fold rhs params into SQL text the same way
    _extract_params does for where leafs."""
    params = []
    for expr in _select_exprs(query):
        _, ps = compiler.compile(expr)
        params.extend(ps)
    return params


def _row_params(compiler, query):
    """The full param list as_sql() emits: select-clause params first,
    then the where/having/qualify tree's."""
    return [
        *_select_params(compiler, query),
        *_extract_params(compiler, query.where, query.group_by is not None),
    ]


def _shape_matches_nothing(shape):
    """Whether the shape itself proves the query returns no rows: an `in` with
    no values or a [n:n] slice - the only provable cases, so a value-dependent
    EmptyResultSet can never be cached against a shape it shares."""
    low_high = shape[-2:]  # low_mark, high_mark
    if low_high[1] is not None and low_high[0] == low_high[1]:
        return True
    return any(
        isinstance(sig[2], tuple) and sig[2][:2] == ("in", 0) for sig in _sig_leaves(shape[7])
    )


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
        # same state (alias_map gains the base table, alias_refcount is
        # reset by as_sql() before returning).
        if all(query.alias_refcount[a] == 0 for a in query.alias_map):
            refcounts_before = query.alias_refcount.copy()
            query.get_initial_alias()
            query.reset_refcounts(refcounts_before)
        try:
            params = _row_params(compiler, query)
        except EmptyResultSet:
            return compiler, None
        return compiler, (sql, tuple(params))
    # A repeat Query object whose alias bookkeeping moved on (compiles
    # materialize select_related joins into alias_map) still fingerprints
    # to the same compiled SQL - reuse it and learn this shape too.
    cached = getattr(query, "_dj_mint_compile", None)
    if cached is not None and cached[0] == db and cached[1] == _compile_fingerprint(query):
        if cached[3] is not None:
            _SHAPE_CACHE[key] = (cached[2], cached[3][0])
        return cached[2], cached[3]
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
        extracted = _row_params(compiler, query)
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
# Value literals and parameter-free Aggregates over whitelisted aliases
# (AggregateQuery wrappers for sliced/distinct counts carry none or extra
# aliases).


def _col_alias(expr):
    """The table alias a column expression sits on, following transforms."""
    while isinstance(expr, Transform):
        expr = expr.lhs
    return expr.alias if isinstance(expr, Col) else None


def _value_placeholder_safe(expr):
    """False when a Value's output_field wraps the %s marker in SQL text
    (get_placeholder_sql, e.g. %s::jsonb): that text varies per field, which
    a bare ("value",) sig can't see, so the shape can't be trusted."""
    field = expr._output_field_or_none
    return field is None or not hasattr(field, "get_placeholder_sql")


def _field_sig(field):
    """Conversion-relevant fingerprint of an output_field: the plan binds
    field-derived converters per shape, so two exprs differing only in
    output_field must not share one."""
    if field is None:
        return None
    try:
        internal = field.get_internal_type()
    except Exception:
        internal = None
    return (type(field), internal)


def _of_sig(expr):
    """_field_sig() of an expr's output_field. _output_field_or_none is NOT
    None-safe - it calls output_field, which resolves and can raise
    FieldError (mixed-type F-arithmetic); an expr whose field can't be
    resolved just gets no field sig (stock defers that raise to eval)."""
    try:
        field = expr._output_field_or_none
    except FieldError:
        return None
    return _field_sig(field)


# Aggregates whose SQL the whitelist understands: the stock classes only.
# A custom subclass can override as_<vendor>()/template to emit anything
# under a colliding sig - stock path for those.
_AGGREGATE_TYPES = set()


def _collect_aggregates(cls):
    for sub in cls.__subclasses__():
        if sub.__module__ == "django.db.models.aggregates":
            _AGGREGATE_TYPES.add(sub)
        _collect_aggregates(sub)


_collect_aggregates(Aggregate)

# Constructor-arg names _expr_sig()'s aggregate branch models structurally;
# every other bound arg (StdDev's sample, custom extras) goes into the sig
# verbatim via Expression.identity.
_AGG_MODELED_ARGS = {
    "expression",
    "expressions",
    "filter",
    "order_by",
    "distinct",
    "default",
}


def _expr_sig(expr, base_table, alias_map, connection):
    """Structural sig for a whitelisted select-clause expression, or None.

    Covers the resolved exprs that can appear in annotation_select, select
    (values(**exprs)) and group_by, plus as lookup lhs's (annotation refs):
    Value/Col/Transform columns, stock aggregates (optionally FILTER-ed and
    ORDER-ed), Case/When, and combined/wrapped expressions. The sig must
    capture everything that changes the emitted SQL text for equal inputs -
    rhs params are the callers' job (they come out of compile())."""
    if type(expr) is Value:
        # The value lands in params (SELECT %s AS "a"), not the SQL - as
        # long as no placeholder SQL text depends on the output_field and
        # the value isn't None (None folds into a NULL literal in the text).
        if not _value_placeholder_safe(expr):
            return None
        return ("value", expr.value is None, _of_sig(expr))
    if isinstance(expr, (Col, Transform)):
        sig = _lhs_sig(expr)
        alias = _col_alias(expr)
        if sig is None or (alias != base_table and alias not in alias_map):
            return None
        return ("lhs", sig)
    if type(expr) is Star:
        return ("star",)
    if type(expr) in _AGGREGATE_TYPES:
        srcs = expr.get_source_expressions()
        # source_expressions is (*sources, filter, order_by). FILTER's
        # condition is a resolved WhereNode (sig'd like the query where);
        # order_by is an OrderByList of OrderBy exprs.
        if len(srcs) < 2:
            return None
        # default= resolves to Coalesce before reaching here - reject the
        # raw attr anyway so un-resolved exprs can't slip through.
        if getattr(expr, "default", None) is not None:
            return None
        *src_exprs, agg_filter, agg_order = srcs
        src_sigs = []
        for src in src_exprs:
            sig = _expr_sig(src, base_table, alias_map, connection)
            if sig is None:
                return None
            src_sigs.append(sig)
        filter_sig = None
        if agg_filter is not None:
            filter_sig = _where_sig(agg_filter.condition, base_table, connection, alias_map)
            if filter_sig is None:
                return None
        order_sig = None
        if agg_order is not None:
            order_sig = _expr_sig(agg_order, base_table, alias_map, connection)
            if order_sig is None:
                return None
        try:
            extra_args = tuple(kv for kv in expr.identity[1:] if kv[0] not in _AGG_MODELED_ARGS)
        except (AttributeError, TypeError):
            return None
        return (
            type(expr),
            tuple(src_sigs),
            getattr(expr, "distinct", False),
            filter_sig,
            order_sig,
            extra_args,
            _of_sig(expr),
        )
    if type(expr) is Case:
        sigs = [
            _expr_sig(src, base_table, alias_map, connection)
            for src in expr.get_source_expressions()
        ]
        if not all(sigs):
            return None
        return (type(expr), tuple(sigs), _of_sig(expr))
    if type(expr) is When:
        cond, then = expr.get_source_expressions()
        cond_sig = _where_sig(cond, base_table, connection, alias_map)
        then_sig = _expr_sig(then, base_table, alias_map, connection)
        if cond_sig is None or then_sig is None:
            return None
        return (type(expr), cond_sig, then_sig)
    if type(expr) is CombinedExpression:
        lhs_sig = _expr_sig(expr.lhs, base_table, alias_map, connection)
        rhs_sig = _expr_sig(expr.rhs, base_table, alias_map, connection)
        if lhs_sig is None or rhs_sig is None:
            return None
        return (
            type(expr),
            expr.connector,
            lhs_sig,
            rhs_sig,
            _of_sig(expr),
        )
    if type(expr) is NegatedExpression:
        (src,) = expr.get_source_expressions()
        sig = _expr_sig(src, base_table, alias_map, connection)
        return (type(expr), sig) if sig is not None else None
    if type(expr) is ExpressionWrapper:
        (src,) = expr.get_source_expressions()
        sig = _expr_sig(src, base_table, alias_map, connection)
        if sig is None:
            return None
        return (type(expr), sig, _of_sig(expr))
    if type(expr) is OrderBy:
        sig = _expr_sig(expr.expression, base_table, alias_map, connection)
        if sig is None:
            return None
        return (type(expr), sig, expr.descending, expr.nulls_first, expr.nulls_last)
    if isinstance(expr, OrderByList):
        sigs = [
            _expr_sig(src, base_table, alias_map, connection)
            for src in expr.get_source_expressions()
        ]
        return (type(expr), tuple(sigs)) if all(sigs) else None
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
    # Same allowance as _query_shape: every alias must be a plain keyed
    # Join/BaseTable; an empty alias_map means no joins were ever resolved.
    for join in query.alias_map.values():
        if not isinstance(join, (BaseTable, Join)) or getattr(join, "filtered_relation", None):
            return None
    where = _where_sig(query.where, base_table, connection, query.alias_map)
    if where is None:
        return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    select_sig = []
    for alias, expr in query.annotation_select.items():
        sig = _expr_sig(expr, base_table, query.alias_map, connection)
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
    """Params as_sql() would emit: select-clause params first (compiling
    each annotation_select expr reproduces literals, transform-internal
    params and any restructuring), then the where tree's process_rhs()
    params."""
    params = []
    for expr in query.annotation_select.values():
        _, ps = compiler.compile(expr)
        params.extend(ps)
    params.extend(_extract_params(compiler, query.where, query.group_by is not None))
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
        if extracted is not None and same_values(list(params), extracted):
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
