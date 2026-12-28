"""Shape-keyed compiled-SQL cache: structural fingerprints ("shapes") of whitelisted queries,
and the param re-derivation that lets one compile serve every query of the same shape.

cached_compile() above reuses SQL for the same Query object (repeat
iterator()); this cache reuses it across DIFFERENT queryset objects of the
same shape - the common per-request pattern: `Model.objects.filter(x=n)`
builds a fresh Query each call but produces identical SQL with different
params. So the key is structural (model + leaf structure + ordering +
limits + selected columns, never object ids), and params are re-derived
per hit by the same process_rhs() calls as_sql() makes.

Safety: a shape only enters the cache when (a) it survives the whitelist
(concrete-field lookups, plain joins and whitelisted annotation_select
exprs; no extra/combinators/subquery internals/etc.) and
(b) the extracted params equal Django's own params, value by value and type
by type (same_values()). A mismatch marks the shape LEFT_TO_DJANGO forever:
a wrong guess can never serve wrong SQL, it just stops caching. The idea is
the same as djox's fast lane (djox._fast_lane.statements), applied to an
already-built Query rather than a deferred query note.
"""

import copy
import datetime
import decimal
import threading
import uuid
from contextlib import contextmanager
from functools import cache

import django
from django.core.exceptions import EmptyResultSet, FieldError
from django.db import connections
from django.db.models import Model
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
from django.db.models.fields.related import ForeignObject
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.db.models.lookups import In, IntegerFieldOverflow, IsNull, Lookup, Transform
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils.datastructures import OrderedSet

from .cache import LEFT_TO_DJANGO, SHAPE_CACHE, SHAPE_SEEN
from .execute import compile_fingerprint, compile_query, detach_compiler


def _dfs_leaves(node):
    """Every Lookup in the where tree, in the order compile() visits them."""
    for child in node.children:
        if isinstance(child, WhereNode):
            yield from _dfs_leaves(child)
        else:
            yield child


def column_sig(lhs):
    """Structural fingerprint of a leaf lhs: (alias, attname) for a Col,
    (class, lookup_name, inner_sig) for transforms - the same lhs expression
    Django would build for the same field/transform chain."""
    if isinstance(lhs, Col):
        return (lhs.alias, lhs.target.attname)
    if isinstance(lhs, Transform):
        inner = column_sig(lhs.lhs)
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


BAD_DETAIL = object()


def _prepped_in_values(lookup_cls, output_field, rhs):
    """The values `In` actually dedupes, given *raw* filter values, or None when that can't be
    determined here.

    Django dedupes (`OrderedSet`) AFTER get_prep_value(), not before. Deduping raw values gets
    the placeholder count wrong in both directions: `[0, 0.0]` is one value raw (0 == 0.0) but
    two on a CharField ("0", "0.0"); `[1, "1"]` is two raw but one on an IntegerField.
    """
    if len(rhs) <= 1:
        return list(rhs)  # nothing to merge
    if lookup_cls is not In:
        return None  # RelatedIn, KeyTransformIn, ...: their own prep rules
    if not lookup_cls.prepare_rhs or not hasattr(output_field, "get_prep_value"):
        return list(rhs)
    return [output_field.get_prep_value(v) for v in rhs]


# Exact builtin value types that are never expressions (no resolve_expression), so an `in` list
# made only of them needs no per-item probe.
_NOT_EXPRESSIONS = frozenset(
    {
        str,
        int,
        bool,
        float,
        bytes,
        type(None),
        decimal.Decimal,
        uuid.UUID,
        datetime.date,
        datetime.datetime,
        datetime.time,
        datetime.timedelta,
    }
)


# How far a lookup class's SQL can be reused (sql_trust())
BY_SHAPE = "shape"  # for every value with the same lookup_detail()
BY_VALUE_TYPE = "value type"  # only for values of one type


@cache
def sql_trust(lookup_cls):
    """BY_SHAPE, BY_VALUE_TYPE, or None if the class's SQL can't be reused for another value.

    A lookup may write its SQL from its value, and comparing params when a shape is filled can't
    see that: the next value is the one that gets the wrong SQL. So the methods have to be ones
    that were read: Django's core lookups (lookup_detail() keys what their SQL depends on) and
    contrib.postgres's, where DateTimeRangeContains casts a date but not a range. A class from
    anywhere else is trusted only if it defines no methods of its own. That leaves out GeoDjango,
    whose SQL depends on a geometry's SRID.
    """
    trust = BY_SHAPE
    for cls in lookup_cls.__mro__:
        module = cls.__module__
        if cls is object or module.startswith("django.db.models."):
            continue
        if module.startswith("django.contrib.postgres."):
            trust = BY_VALUE_TYPE
        elif any(
            hasattr(v, "__get__")
            for name, v in vars(cls).items()
            if name not in ("__dict__", "__weakref__")
        ):
            return None
    return trust


def lookup_detail(lookup_cls, output_field, rhs, connection, prepped=True, plain=frozenset()):
    """The value-dependent tail of a leaf signature - shared by leaf_sig()
    (real leafs) and lazy/build.py's _spec_detail (leaf specs), so both compute
    the same detail from (class, lhs output_field, rhs) without needing a
    constructed leaf. BAD_DETAIL when the rhs can't be fingerprinted.

    detail holds what, besides class+field, changes the SQL: the deduplicated
    count for `in` (`IN (%s,%s)` varies by count), the rhs for `isnull`
    (IS NULL vs IS NOT NULL) and for booleans (some versions write
    `WHERE "flag"` with no param at all).
    """
    trust = sql_trust(lookup_cls)
    if trust is None:
        return BAD_DETAIL
    if (
        not prepped
        and rhs is not None
        and not isinstance(rhs, (list, tuple, Model))
        and not issubclass(lookup_cls, (IsNull, In))
        and lookup_cls.prepare_rhs
        and hasattr(output_field, "get_prep_value")
    ):
        # Raw filter value: classify what Django's leaf will actually hold, i.e. the value after
        # get_prep_value() (BooleanField turns 1/0 into True/False, and on backends that
        # render bool rhs as `WHERE col` / `WHERE NOT col` the SQL text depends on which).
        try:
            rhs = output_field.get_prep_value(rhs)
        except Exception:  # noqa: BLE001 - get_prep_value() is user code: stock raises it
            return BAD_DETAIL
    if issubclass(lookup_cls, IsNull):
        detail = ("isnull", rhs)
    elif issubclass(lookup_cls, In):
        try:
            if prepped or (plain and lookup_cls is In and set(map(type, rhs)) <= plain):
                # `plain`: types whose get_prep_value() returns each item unchanged here
                # (lazy.resolve._plain_value_types()), so the raw items are what In dedupes.
                values = rhs
            else:
                values = _prepped_in_values(lookup_cls, output_field, rhs)
            if values is None:
                return BAD_DETAIL
            deduped = OrderedSet(values)
            deduped.discard(None)
        except Exception:  # noqa: BLE001 - see below
            # Unhashable values (Django keeps duplicates) or a value get_prep_value() rejects
            # (stock raises when it builds the leaf; the realized query will do the same).
            return BAD_DETAIL
        types = set(map(type, deduped))
        if not types <= _NOT_EXPRESSIONS and any(hasattr(v, "resolve_expression") for v in deduped):
            # A list rhs is "direct" even when its items are expressions
            # (F(), KeyTransform) - those compile into per-item SQL text,
            # not params, so the shape can't fingerprint them.
            return BAD_DETAIL
        # Value-dependent rhs SQL: KeyTransformIn wraps every param whose
        # adapted form is not 'null'/'true'/'false' in JSON_EXTRACT(), so
        # `in=[True]` and `in=[7]` produce different IN(...) text under the
        # same class+count. Tag each slot by that literal split (bool can't be subclassed, so
        # no bool among the types means no "lit" slot).
        if bool in types:
            tags = tuple("lit" if isinstance(v, bool) else "ext" for v in deduped)
        else:
            tags = ("ext",) * len(deduped)
        detail = ("in", len(deduped), tags)
    elif isinstance(rhs, (list, tuple)):
        if any(hasattr(v, "resolve_expression") for v in rhs):
            # Expression items compile into per-item SQL text, not params.
            return BAD_DETAIL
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
    elif trust is BY_VALUE_TYPE:
        detail = ("type", type(rhs))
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
                    return BAD_DETAIL
        except TypeError:
            return BAD_DETAIL
    return detail


def leaf_sig(leaf, base_table, connection, alias_map=None):
    """(class, lhs sig, detail) for a whitelist leaf, or None.

    A Col/Transform lhs sigs by column; anything else (a resolved aggregate
    or select-expression lhs - filtering on an annotation lands such leafs
    in the where tree, and the compiler pushes aggregate ones to HAVING)
    sigs through expr_sig()."""
    if not isinstance(leaf, Lookup) or leaf.bilateral_transforms or not leaf.rhs_is_direct_value():
        return None
    if isinstance(leaf.lhs, (Col, Transform)):
        lhs_sig = column_sig(leaf.lhs)
    else:
        lhs_sig = expr_sig(leaf.lhs, base_table, alias_map or {}, connection)
    if lhs_sig is None:
        return None
    detail = lookup_detail(type(leaf), leaf.lhs.output_field, leaf.rhs, connection)
    if detail is BAD_DETAIL:
        return None
    return (type(leaf), lhs_sig, detail)


def where_sig(node, base_table, connection, alias_map=None):
    """(connector, negated, child sigs) for a where tree, or None to bail."""
    if not isinstance(node, WhereNode):
        return None
    sigs = []
    for child in node.children:
        if isinstance(child, WhereNode):
            sig = where_sig(child, base_table, connection, alias_map)
        else:
            sig = leaf_sig(child, base_table, connection, alias_map)
        if sig is None:
            return None
        sigs.append(sig)
    return (node.connector, node.negated, tuple(sigs))


def sr_sig(select_related):
    """Hashable fingerprint of query.select_related: nested dict of relation
    names, or False/True for none/all."""
    if isinstance(select_related, dict):
        return tuple(sorted((name, sr_sig(sub)) for name, sub in select_related.items()))
    return select_related


def plain_join_field(join_field):
    """True when join_field's JOIN condition is just its join columns.

    A relation may add its own condition to the ON clause (`get_extra_restriction()`:
    GenericRelation's content type, a custom ForeignObject's StartsWith). join_spec() keys a join
    by its columns only, so two such relations over the same columns - even with no columns at
    all - would share one cached SQL text. A reverse rel delegates to its field."""
    if isinstance(join_field, ForeignObjectRel):
        if type(join_field).get_extra_restriction is not ForeignObjectRel.get_extra_restriction:
            return False
        join_field = join_field.field
    restriction = getattr(type(join_field), "get_extra_restriction", None)
    return restriction is ForeignObject.get_extra_restriction


def plain_joins(query):
    """Every alias_map entry is the base table or a Join that join_spec() fully keys."""
    for join in query.alias_map.values():
        if type(join) is BaseTable:
            continue
        if (
            not isinstance(join, Join)
            or join.filtered_relation
            or not plain_join_field(join.join_field)
        ):
            return False
    return True


def join_spec(query):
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


def query_shape(query, connection):
    """The structural fingerprint of a cacheable query, or None to compile
    normally. Everything not covered by the key is required to be absent:
    extra, combinators, DISTINCT ON (distinct fields), FOR UPDATE, subquery/prefetch internals.
    Joins - from select_related or lookups spanning relations - are covered
    by the key itself: leaf sigs carry their resolved lhs alias, and
    _lookup_joins/used_aliases/alias_map/sig of select_related pin down the
    join structure. Annotations are whitelisted per expression by
    expr_sig() (Value/Col/Transform/Aggregate/Case/When/combined exprs
    over whitelisted aliases), group_by is sig'd too, and their
    select-clause params are re-derived like the where's.

    A project's own Query class is refused: it can compile, or filter, differently
    (django-cte, django-tree-queries), and nothing in the key would say so.
    """
    if (
        type(query) is not Query
        or query.extra
        or query.extra_select
        or query.extra_select_mask
        or query.extra_tables
        or query.extra_order_by
        or query.combinator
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
    # Every alias_map entry is fully keyed by join_spec() below - alias,
    # parent, join type and ON columns. What must stay out is a join whose
    # semantics the key can't see: filtered relations and relations with their own
    # restriction (custom ON clauses, plain_join_field) and non-Join/BaseTable
    # entries (subquery machinery).
    if not plain_joins(query):
        return None
    # Annotations first: one that can't be sig'd (a Subquery) ends the walk before the where tree.
    # Selected annotations sig through expr_sig(), as (alias, sig) in select order. Annotations
    # masked out of annotation_select (annotate().values() subsets, alias()) are keyed too, as
    # (alias, sig, None): they emit no SQL of their own, but their joins hold the alias refcounts
    # that decide which alias_map entries reach the FROM clause, and join_spec() can't see those.
    # (values_list("fk_id") leaves a trimmed, unreferenced join in alias_map; a masked
    # Count("fk__name") references the same join, so without this the two shared SQL.)
    if not set(query.annotation_select) <= set(query.annotations):
        return None
    ann_sig = []
    for alias, expr in query.annotation_select.items():
        sig = expr_sig(expr, base_table, query.alias_map, connection)
        if sig is None:
            return None
        ann_sig.append((alias, sig))
    if len(query.annotations) != len(ann_sig):
        selected = query.annotation_select
        for alias, expr in query.annotations.items():
            if alias in selected:
                continue
            sig = expr_sig(expr, base_table, query.alias_map, connection)
            if sig is None:
                return None
            ann_sig.append((alias, sig, None))
    where = where_sig(query.where, base_table, connection, query.alias_map)
    if where is None:
        return None
    # values()/values_list() put their columns in select; each must be a
    # whitelisted select-clause expr (Cols over booked aliases, Values,
    # expression trees expr_sig() understands).
    for expr in query.select:
        if expr_sig(expr, base_table, query.alias_map, connection) is None:
            return None
    if not all(isinstance(n, str) for n in (*query.order_by, *query.extra_order_by)):
        return None
    if query.selected is not None:
        # Mask entries holding expr objects directly bypass the select and
        # annotation_select loops - sig them too.
        for expr in query.selected.values():
            if not isinstance(expr, (str, int)) and (
                expr_sig(expr, base_table, query.alias_map, connection) is None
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
            expr_sig(expr, base_table, query.alias_map, connection) for expr in group_by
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
        sr_sig(query.select_related),
        join_spec(query),
        tuple(ann_sig),
        group_sig,
        # Plain DISTINCT (no fields) only changes the SELECT keyword and what ORDER BY adds.
        bool(query.distinct),
        # low/high stay last: shape_matches_nothing() reads shape[-2:].
        query.low_mark,
        query.high_mark,
    )


def extract_params(compiler, where, must_group_by=False):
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


def select_exprs(query):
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
    extract_params does for where leafs."""
    params = []
    for expr in select_exprs(query):
        _, ps = compiler.compile(expr)
        params.extend(ps)
    return params


def _row_params(compiler, query):
    """The full param list as_sql() emits: select-clause params first,
    then the where/having/qualify tree's."""
    return [
        *_select_params(compiler, query),
        *extract_params(compiler, query.where, query.group_by is not None),
    ]


def shape_matches_nothing(shape):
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
    """Leaf sigs that must all hold for a row to match: those reached through un-negated ANDs.

    An empty `in` under an OR or a NOT does not make the query empty (`NOT (x IN ())` matches
    everything), so those subtrees are not searched."""
    connector, negated, children = sig
    if connector != "AND" or negated:
        return
    for child in children:
        if child[0] in ("AND", "OR"):  # nested WhereNode sig: (connector, negated, sigs)
            yield from _sig_leaves(child)
        else:
            yield child


def _state(obj):
    """Attribute state of an object that has no __eq__ of its own: its __dict__ plus any
    __slots__ values. None when there is nothing to compare."""
    state = dict(getattr(obj, "__dict__", None) or {})
    for cls in type(obj).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        for name in (slots,) if isinstance(slots, str) else slots:
            if name not in ("__dict__", "__weakref__") and hasattr(obj, name):
                state[name] = getattr(obj, name)
    return state or None


def same_value(a, b):
    """Whether two params are the same parameter: same type and equal.

    Objects that inherit identity equality (psycopg's Jsonb wrapper is the common one) are
    equal when their attribute state is: two `Jsonb(7)` built from the same value are the same
    param even though `Jsonb(7) != Jsonb(7)`."""
    if type(a) is not type(b):
        return False
    if a == b:
        return True
    if type(a).__eq__ is object.__eq__:
        state = _state(a)
        return state is not None and state == _state(b)
    return False


def same_values(first, second):
    """Whether two param lists are equal, value by value and type by type
    (`True == 1` in Python, but they are not the same parameter)."""
    if len(first) != len(second):
        return False
    return all(same_value(a, b) for a, b in zip(first, second, strict=True))


class _PlainCompile(threading.local):
    on = False


PLAIN_COMPILE = _PlainCompile()


@contextmanager
def plain_compile():
    """Compile normally in this block, without walking a shape: for a fetch the lazy layer
    already counted as a first sight (cache.SeenSet), whose second sight it fills itself. The
    shape walk would only record a sight that nothing reads."""
    previous = PLAIN_COMPILE.on
    PLAIN_COMPILE.on = True
    try:
        yield
    finally:
        PLAIN_COMPILE.on = previous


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
    if PLAIN_COMPILE.on:
        return None  # a first sight the lazy layer already counted (plain_compile())
    connection = connections[db]
    shape = query_shape(query, connection)
    if shape is None:
        return None
    key = (query.model, db, shape)
    entry = SHAPE_CACHE.get(key)
    if entry is LEFT_TO_DJANGO:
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
    if SHAPE_SEEN.first_sight(key):
        return None  # compile normally; the second sight fills the entry (cache.SeenSet)
    # A repeat Query object whose alias bookkeeping moved on (compiles
    # materialize select_related joins into alias_map) still fingerprints
    # to the same compiled SQL - reuse it and learn this shape too.
    cached = getattr(query, "_dj_mint_compile", None)
    if cached is not None and cached[0] == db and cached[1] == compile_fingerprint(query):
        if cached[3] is not None:
            SHAPE_CACHE.put(key, (detach_compiler(cached[2]), cached[3][0]))
        return cached[2], cached[3]
    compiler = query.get_compiler(using=db)
    compiled = compile_query(compiler)
    if compiled is None:
        if shape_matches_nothing(shape):
            SHAPE_CACHE.put(key, (detach_compiler(compiler), None))
        return compiler, None
    sql, params = compiled
    try:
        extracted = _row_params(compiler, query)
    except EmptyResultSet:
        extracted = None
    if extracted is not None and same_values(params, extracted):
        SHAPE_CACHE.put(key, (detach_compiler(compiler), sql))
    else:
        SHAPE_CACHE.put(key, LEFT_TO_DJANGO)
    return compiler, compiled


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
    except Exception:  # noqa: BLE001 - custom fields can raise anything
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

# Constructor-arg names expr_sig()'s aggregate branch models structurally;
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


def expr_sig(expr, base_table, alias_map, connection):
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
        sig = column_sig(expr)
        alias = _col_alias(expr)
        if sig is None or (alias != base_table and alias not in alias_map):
            return None
        return ("lhs", sig)
    if type(expr) is Star:
        return ("star",)
    if type(expr) in _AGGREGATE_TYPES:
        srcs = expr.get_source_expressions()
        # Django 6.0+: (*sources, AggregateFilter, order_by); the filter's `.condition` is a
        # resolved WhereNode (sig'd like the query where) and order_by an OrderByList.
        # Django 5.2:  (*sources, filter) where the filter already is the resolved WhereNode,
        # and aggregates have no order_by.
        if len(srcs) < 2:
            return None
        # default= resolves to Coalesce before reaching here - reject the
        # raw attr anyway so un-resolved exprs can't slip through.
        if getattr(expr, "default", None) is not None:
            return None
        if django.VERSION < (6, 0):
            *src_exprs, agg_filter = srcs
            agg_order = None
        else:
            *src_exprs, agg_filter, agg_order = srcs
            agg_filter = getattr(agg_filter, "condition", agg_filter)
        src_sigs = []
        for src in src_exprs:
            sig = expr_sig(src, base_table, alias_map, connection)
            if sig is None:
                return None
            src_sigs.append(sig)
        filter_sig = None
        if agg_filter is not None:
            filter_sig = where_sig(agg_filter, base_table, connection, alias_map)
            if filter_sig is None:
                return None
        order_sig = None
        if agg_order is not None:
            order_sig = expr_sig(agg_order, base_table, alias_map, connection)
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
            expr_sig(src, base_table, alias_map, connection)
            for src in expr.get_source_expressions()
        ]
        if not all(sigs):
            return None
        return (type(expr), tuple(sigs), _of_sig(expr))
    if type(expr) is When:
        cond, then = expr.get_source_expressions()
        cond_sig = where_sig(cond, base_table, connection, alias_map)
        then_sig = expr_sig(then, base_table, alias_map, connection)
        if cond_sig is None or then_sig is None:
            return None
        return (type(expr), cond_sig, then_sig)
    if type(expr) is CombinedExpression:
        lhs_sig = expr_sig(expr.lhs, base_table, alias_map, connection)
        rhs_sig = expr_sig(expr.rhs, base_table, alias_map, connection)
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
        sig = expr_sig(src, base_table, alias_map, connection)
        return (type(expr), sig) if sig is not None else None
    if type(expr) is ExpressionWrapper:
        (src,) = expr.get_source_expressions()
        sig = expr_sig(src, base_table, alias_map, connection)
        if sig is None:
            return None
        return (type(expr), sig, _of_sig(expr))
    if type(expr) is OrderBy:
        sig = expr_sig(expr.expression, base_table, alias_map, connection)
        if sig is None:
            return None
        return (type(expr), sig, expr.descending, expr.nulls_first, expr.nulls_last)
    if isinstance(expr, OrderByList):
        sigs = [
            expr_sig(src, base_table, alias_map, connection)
            for src in expr.get_source_expressions()
        ]
        return (type(expr), tuple(sigs)) if all(sigs) else None
    return None
