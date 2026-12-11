"""Deferred queryset construction (djox-style op notes).

Whitelisted queryset methods - filter()/exclude() with direct-value kwargs,
order_by() with strings, reverse(), and [a:b] slices - don't build a Query.
They record an op on a LazyQuerySet, a real QuerySet subclass whose .query
property replays the ops onto a real queryset on first touch, so any
non-whitelisted method (annotate, values, prefetch, ...) gets exact stock
semantics transparently.

The whitelisted evals (_fetch_all/list(), iterator(), count(), exists())
translate the ops into _query_shape()'s format and share _SHAPE_CACHE with
the compiled path: on a hit no Query is materialized at all. Where params
come from re-instantiated lookup objects (field.get_col() + get_lookup())
driven through the same process_rhs() calls as_sql() makes.

Safety: per lazy shape, the first eval replays the ops onto a real queryset,
verifies lazy_shape == _query_shape(realized.query) AND that lazily-derived
params same_values() the real compiled params; either mismatch marks the
lazy key LEFT_TO_DJANGO and every later eval materializes. SQL always comes
from Django's own as_sql() on the miss.
"""

import copy

from django.core.exceptions import EmptyResultSet, FieldDoesNotExist
from django.db import connections
from django.db.models import Field, Model, Q
from django.db.models.expressions import Col, Expression, Value
from django.db.models.fields.json import JSONField
from django.db.models.lookups import In, IsNull
from django.db.models.query import (
    GET_ITERATOR_CHUNK_SIZE,
    REPR_OUTPUT_SIZE,
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.constants import LOOKUP_SEP
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from ._djmint import convert_iter, fetch_convert, fetch_hydrate, hydrate_iter
from .compiler import (
    _LEFT_TO_DJANGO,
    _MAX_SHAPES,
    _QS_CAPTURE,
    _SHAPE_CACHE,
    _UNEXTRACTABLE,
    _compile_fingerprint,
    _leaf_sig,
    _lhs_sig,
    _query_shape,
    _shape_matches_nothing,
    _sr_sig,
    execute_native,
    same_values,
)
from .eligibility import fetch_mode
from .iterables import (
    _STOCK_COUNT,
    _STOCK_EXISTS,
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
    ValuesKind,
    _fetch_one,
    _model_plan,
    _prefix_params,
    _values_plan,
)

_STOCK_FILTER = QuerySet.filter
_STOCK_EXCLUDE = QuerySet.exclude
_STOCK_ORDER_BY = QuerySet.order_by
_STOCK_SELECT_RELATED = QuerySet.select_related
_STOCK_VALUES = QuerySet.values
_STOCK_VALUES_LIST = QuerySet.values_list
_STOCK_REVERSE = QuerySet.reverse
_STOCK_GETITEM = QuerySet.__getitem__


_REALIZE = object()
_NO_SHAPE = object()
_VALUES_KINDS = {
    ValuesIterable: (MintValuesIterable, ValuesKind.DICT),
    ValuesListIterable: (MintValuesListIterable, ValuesKind.TUPLE),
    FlatValuesListIterable: (MintFlatValuesListIterable, ValuesKind.FLAT),
}

# Lazy shapes proven divergent from the real query's shape (or whose lazy
# params didn't match): never retried. Separate from _SHAPE_CACHE so lazy
# bookkeeping can't masquerade as cached SQL and the cache stays shareable.
_LAZY_LEFT = set()


def _forget_lazy_shapes(**_details):
    _LAZY_LEFT.clear()
    _PARAM_COMPILERS.clear()


from django.core.signals import setting_changed  # noqa: E402

setting_changed.connect(_forget_lazy_shapes)


def _resolve_chain(model, parts):
    """(hops, leaf_field) resolving `parts` as a field chain, or None.

    hops = [(parent_alias, table_alias, relation_field), ...] for the
    forward FK/O2O relations traversed. Django's setup_joins() names a join
    by the joined table when it's free and T%d aliases otherwise - we only
    reproduce the free-name case and bail on repeats (self-joins, same
    table twice)."""
    cur = model
    hops = []
    used = {model._meta.db_table}
    field = None
    for i, part in enumerate(parts):
        try:
            f = cur._meta.pk if part == "pk" else cur._meta.get_field(part)
        except Exception:
            return None
        if not isinstance(f, Field):
            return None  # reverse rels (ManyToOneRel & friends): no get_col
        field = f
        if i < len(parts) - 1:
            # More parts follow: must be a forward relation to traverse.
            if not (f.is_relation and f.related_model and (f.many_to_one or f.one_to_one)):
                return None
            table = f.related_model._meta.db_table
            if table in used:
                return None
            used.add(table)
            hops.append((cur._meta.db_table, table, f))
            cur = f.related_model
    return hops, field


def _join_cols(field):
    """Django Join.join_cols for a forward relation field: (lhs column on the
    parent table, rhs column on the joined table) pairs. None for field
    types outside the FK/O2O model (M2M fields join via their through
    table)."""
    local, remote = (
        getattr(field, "local_related_fields", None),
        getattr(field, "foreign_related_fields", None),
    )
    if not local or not remote:
        return None
    return tuple((f.column, t.column) for f, t in zip(local, remote, strict=False))


def _pure_accessors(owner):
    """owner's get_lookup/get_transform are the RegisterLookupMixin registry
    readers, not custom overrides.

    Resolution calls these accessors; a user-defined transform class can
    override them with side effects (the suite's TrackCallsYearTransform
    records every call). Probing an overridden accessor and then bailing to
    stock would double-fire it - the lazy path must leave the call sequence
    exactly as stock's own build_lookup() would produce. JSONField's
    get_transform is the known pure exception: it mints KeyTransform classes
    on demand and key transforms cannot resolve without it.
    """
    get_lookup = getattr(type(owner), "get_lookup", None)
    if get_lookup is not RegisterLookupMixin.get_lookup:
        return False
    get_transform = getattr(type(owner), "get_transform", None)
    if get_transform is RegisterLookupMixin.get_transform:
        return True
    return isinstance(owner, JSONField) and get_transform is JSONField.get_transform


def _accessor_owner(lhs):
    """The object lhs.get_lookup/get_transform delegates to: a Col forwards
    to its output_field, transforms answer on themselves."""
    return lhs.output_field if isinstance(lhs, Col) else lhs


def _resolve_leaf(model, name, value):
    """(lookup_cls, col, transforms, value, hop_records, join_tables) recipe
    for the Lookup add_q() would build for `name=value`, or None when the
    kwarg is outside the lazy whitelist - expression rhs, unresolvable
    names (stock then runs and raises or handles it canonically).

    A recipe, not the instance itself: process_rhs() can mutate leaf.rhs
    (UUID lookups re-wrap it in Replace() on every call), so each consumer
    re-instantiates the leaf rather than reuse one.

    The field/lookup split follows solve_lookup_type's longest-field-prefix
    rule: `author__name` is (author -> name, exact), `author__in` is
    (author, in), `created__date__gt` is (created -> date transform, gt) -
    find the longest resolvable field chain, run middle parts as transforms
    on the lhs, and let the last part be a lookup name or a transform
    meaning exact."""
    parts = name.split("__")
    resolved = None
    n = len(parts)
    for n in range(len(parts), 0, -1):
        r = _resolve_chain(model, parts[:n])
        if r is not None and r[1] is not None:
            resolved = r
            break
    if resolved is None:
        return None
    hops, field = resolved
    rest = parts[n:]
    if field.many_to_many:
        return None  # M2M leafs always join the through table, not a col
    # _get_col() builds leaf lhs as target.get_col(alias, final_field) - the
    # explicit output_field matters for relations (RelatedExact's prep reads
    # lhs.output_field.path_infos; output_field must be the FK itself).
    alias = hops[-1][1] if hops else model._meta.db_table
    col = field.get_col(alias, field)
    transforms = []
    lhs = col
    # Lookups/transforms resolve on the lhs expression itself (Col -> the
    # field's; transforms like JSON KeyTransform override their registry).
    for tname in rest[:-1]:
        if not _pure_accessors(_accessor_owner(lhs)):
            return None
        tcls = lhs.get_transform(tname)
        if tcls is None:
            return None
        try:
            lhs = tcls(lhs)
        except Exception:
            return None
        transforms.append(tcls)
    if rest:
        lookup_name = rest[-1]
        if not _pure_accessors(_accessor_owner(lhs)):
            return None
        try:
            lookup_cls = lhs.get_lookup(lookup_name)
        except Exception:
            lookup_cls = None
        if not isinstance(lookup_cls, type):
            # Not a lookup - try it as a transform meaning __exact
            # (created__date, created__year).
            tcls = lhs.get_transform(lookup_name)
            if tcls is None:
                return None
            try:
                lhs = tcls(lhs)
            except Exception:
                return None
            transforms.append(tcls)
            lookup_name = "exact"
            if not _pure_accessors(_accessor_owner(lhs)):
                return None
            lookup_cls = lhs.get_lookup("exact")
            if not isinstance(lookup_cls, type):
                return None
    else:
        lookup_name = "exact"
        if not _pure_accessors(_accessor_owner(lhs)):
            return None
        lookup_cls = lhs.get_lookup("exact")
        if not isinstance(lookup_cls, type):
            return None
    if hasattr(value, "resolve_expression") or isinstance(value, (QuerySet, Query)):
        # F(), KeyTransform, Value(), subqueries - rhs_is_direct_value()'s
        # own rule (Django 6 dropped Expression from F's mro).
        return None
    if issubclass(lookup_cls, In):
        if not isinstance(value, (list, tuple)):
            try:
                # Iterators/generators are single-use; both the shape
                # signature and process_rhs() iterate the rhs, so
                # materialize once.
                value = list(value)
            except TypeError:
                return None
        if any(hasattr(v, "resolve_expression") for v in value):
            # Expression items compile into per-item SQL text, not params -
            # the shape sig cannot fingerprint them.
            return None
    elif isinstance(value, (list, tuple)) and any(
        hasattr(v, "resolve_expression") for v in value
    ):
        # has_keys=[KeyTransform(...)] and friends: same non-param SQL.
        return None
    if field.is_relation:
        # check_related_objects(): model instances must be instances of the
        # field's related model - mismatches are stock's ValueError.
        related = field.related_model
        vals = value if isinstance(value, (list, tuple)) else (value,)
        for v in vals:
            if isinstance(v, Model) and not isinstance(v, related):
                return None
    # Table bookkeeping, mirroring setup_joins():
    # - hop_records: (parent_alias, table, relation_field) per traversed
    #   hop - the joins that are actually emitted, which used_aliases
    #   records.
    # - join_tables: hop tables plus, for a leaf ON a relation field
    #   (author_id=1, author__isnull), the related table itself, which gets
    #   bookkept into _lookup_joins/alias_map even though no JOIN is emitted.
    hop_records = tuple(hops)
    join_tables = tuple(table for _, table, _ in hops)
    if field.is_relation and field.related_model is not None:
        join_tables += (field.related_model._meta.db_table,)
    try:
        leaf = lookup_cls(lhs, value)
    except Exception:
        return None
    if leaf.rhs is None and not leaf.can_use_none_as_rhs:
        # build_lookup()'s exact/iexact=None -> IsNull rewrite, decided by
        # the constructed leaf's rhs (a JSONField keeps None as JSON null;
        # Value() rhs and other prep'd Nones leave rhs non-None too).
        if lookup_name not in ("exact", "iexact"):
            return None  # stock raises ValueError - let it
        if not _pure_accessors(_accessor_owner(lhs)):
            return None
        lookup_cls = lhs.get_lookup("isnull")
        if not isinstance(lookup_cls, type):
            return None
        leaf = lookup_cls(lhs, True)
        return (lookup_cls, col, tuple(transforms), True, hop_records, join_tables)
    if not leaf.rhs_is_direct_value() or _lhs_sig(leaf.lhs) is None:
        return None
    return (lookup_cls, col, tuple(transforms), value, hop_records, join_tables)


def _spec_leaf(spec):
    """The Lookup instance a leaf spec describes - re-instantiated per use
    (process_rhs() is not idempotent)."""
    lookup_cls, col, transforms, value, _hops, _joins = spec
    lhs = col
    for tcls in transforms:
        lhs = tcls(lhs)
    return lookup_cls(lhs, value)


def _resolve_specs(model, kwargs):
    """(specs, kwargs) - [(lookup_cls, col, value), ...] in Q's sorted-kwargs
    order, plus kwargs with any single-use iterables materialized for the
    replay path - or None to fall back to stock."""
    specs = []
    norm = None
    for name, value in sorted(kwargs.items()):
        spec = _resolve_leaf(model, name, value)
        if spec is None:
            return None
        specs.append(spec)
        if spec[3] is not value and issubclass(spec[0], In):
            # __in replay needs the materialized list, not the exhausted
            # generator. Other transforms (None -> IsNull(col, True)) are
            # leaf-internal; stock redoes them on replay.
            norm = norm or dict(kwargs)
            norm[name] = spec[3]
    return specs, (norm if norm is not None else dict(kwargs))


def _resolve_q(model, q):
    """(connector, negated, items, n_children) spec tree for a Q object, or
    None. items hold leaf specs or nested trees; n_children is the real
    len(q.children) (empty subtrees count for JoinPromoter voting).

    Children splice per WhereNode.add()'s squash rule: a non-negated child
    node whose connector matches the parent's - or which holds a single
    child - merges its children into the parent."""
    items = []
    for child in q.children:
        if isinstance(child, Q):
            sub = _resolve_q(model, child)
            if sub is None:
                return None
            cconn, cneg, citems, _ = sub
            if citems:
                if not cneg and (cconn == q.connector or len(citems) == 1):
                    items.extend(citems)
                else:
                    items.append(sub)
        elif isinstance(child, tuple) and len(child) == 2:
            spec = _resolve_leaf(model, child[0], child[1])
            # spec[3] is not child[1] means the rhs was materialized (an
            # iterator consumed for __in) - replaying the original Q would
            # then see an exhausted generator: let stock resolve it.
            if spec is None or spec[3] is not child[1]:
                return None
            items.append(spec)
        else:
            return None
    return (q.connector, q.negated, tuple(items), len(q.children))


def _resolve_values_fields(model, fields):
    """The fields tuple as values()/values_list() would store it, or None
    when a name needs machinery outside the lazy whitelist - lookups,
    annotations, expressions and M2M all resolve through Query.set_values()
    internals we don't reproduce."""
    for name in fields:
        if not isinstance(name, str) or LOOKUP_SEP in name:
            return None
        if name == "pk":
            continue
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            return None
        if not getattr(field, "concrete", False) or getattr(field, "many_to_many", False):
            return None
    return fields


def _iter_specs(items):
    """Leaf specs in DFS order across a spec tree's items."""
    for item in items:
        if isinstance(item[0], str):
            yield from _iter_specs(item[2])
        else:
            yield item


def _is_nullable(field):
    """Query.is_nullable(): nullable column or M2M."""
    return bool(field.null or (field.is_relation and field.many_to_many))


def _apply_limits(low, high, start, stop):
    """Query.set_limits()'s accumulate-and-clamp semantics."""
    if stop is not None:
        high = min(high, low + stop) if high is not None else low + stop
    if start is not None:
        low = min(low + start, high) if high is not None else low + start
    return low, high


def _ops_sliced(ops):
    """is_sliced over the recorded slice ops."""
    low, high = 0, None
    for op in ops:
        if op[0] == "slice":
            low, high = _apply_limits(low, high, op[1], op[2])
    return low != 0 or high is not None


def _base_is_clean(qs):
    """Whether a plain queryset is a valid lazy-chain base.

    The lazy cache key encodes only model + recorded ops - state already on
    qs (a where clause, annotations, values(), prefetch, a combinator,
    slicing, ...) is invisible to it and would collide with a pristine base
    producing different SQL. Anything but the QuerySet/Query defaults goes
    stock."""
    if (
        type(qs) is not QuerySet
        or qs._iterable_class is not ModelIterable
        or qs._fields is not None
        or qs._result_cache is not None
        or qs._sticky_filter
        or qs._defer_next_filter
        or qs._prefetch_related_lookups
        or not getattr(qs, "_cloning_enabled", True)
    ):
        return False
    q = qs.query
    return (
        type(q.where) is WhereNode
        and not q.where.children
        and not q.where.negated
        and q.default_cols
        and not q.select
        and q.group_by is None
        and not q.order_by
        and q.low_mark == 0
        and q.high_mark is None
        and not q.distinct
        and not q.distinct_fields
        and not q.select_for_update
        and not q.select_related
        and not q.values_select
        and q.selected is None
        and not q.annotations
        and q.annotation_select_mask is None
        and q.combinator is None
        and not q.extra
        and not q.extra_tables
        and not q.extra_order_by
        and q.deferred_loading == (frozenset(), True)
        and q.explain_info is None
        and q.default_ordering
        and q.standard_ordering
        and not q._filtered_relations
    )


_LOUTER = "LEFT OUTER JOIN"
_INNER = "INNER JOIN"


def _merge(sigs, connector, clause):
    """WhereNode.add()'s squash rule: a non-negated node whose connector
    matches the target's - or which holds a single child - splices its
    children in; anything else lands as a nested node. clause is
    (connector, negated, child sigs)."""
    cconn, cneg, csigs = clause
    if not cneg and (cconn == connector or len(csigs) == 1):
        sigs.extend(csigs)
    else:
        sigs.append((cconn, cneg, tuple(csigs)))


def _leaf_clause(spec, cur_neg, ctx, base, connection):
    """(clause, votes) for one leaf spec, or None.

    clause is the (connector, negated, sigs) node _add_q() would append;
    votes are the join aliases build_filter reports as needed_inner (empty
    for require_outer lookups - isnull/negated - which keep their creation
    join type). Mutates ctx bookkeeping in call order."""
    lookup_cls, col, transforms, value, hop_records, join_tables = spec
    jt = ctx["jt"]
    used = ctx["used"]
    isnull = issubclass(lookup_cls, IsNull)
    # Joins are created LOUTER when the relation field is nullable or the
    # parent join is LOUTER, INNER otherwise (Query.join()).
    parent = base
    for parent_a, table, field in hop_records:
        if table not in jt:
            cols = _join_cols(field)
            if cols is None:
                return None
            jt[table] = [
                parent_a,
                _LOUTER if (jt[parent_a][1] == _LOUTER or _is_nullable(field)) else _INNER,
                cols,
            ]
        parent = table
    field = col.target
    if (
        getattr(field, "is_relation", False)
        and field.related_model is not None
        and not field.many_to_many
    ):
        # A leaf ON a relation (author_id=1, author__isnull) bookkeeps the
        # related table's Join without emitting SQL for it.
        table = field.related_model._meta.db_table
        if table not in jt:
            cols = _join_cols(field)
            if cols is None:
                return None
            jt[table] = [
                parent,
                _LOUTER if (jt[parent][1] == _LOUTER or _is_nullable(field)) else _INNER,
                cols,
            ]
    used.add(base)
    used.update(table for _, table, _ in hop_records)
    used.add(col.alias)
    leaf = _spec_leaf(spec)
    sig = _leaf_sig(leaf, base, connection)
    if sig is None:
        return None
    # build_filter()'s require_outer: isnull=True and every lookup under a
    # negated context withholds its joins from the inner-join votes.
    rhs = getattr(leaf, "rhs", value)
    require_outer = (isnull and rhs is True and not cur_neg) or (
        cur_neg and (not isnull or rhs is False) and rhs is not None
    )
    votes = () if require_outer else set(join_tables)
    clause = ("AND", False, (sig,))
    if cur_neg and (not isnull or rhs is False) and rhs is not None:
        # Negated lookups on a nullable target - or one reached through a
        # LOUTER join - gain a sibling IS NULL leaf so NOT(col != v) keeps
        # NULL rows unselected, matching Django's NULL handling.
        louter = col.alias != base and jt.get(col.alias, (None,))[1] == _LOUTER
        if _is_nullable(col.output_field) or louter:
            if not _pure_accessors(col.output_field):
                return None
            isnull_cls = col.output_field.get_lookup("isnull")
            if (
                isinstance(leaf, In)
                and isinstance(rhs, (list, tuple, set, frozenset))
                and any(v is None for v in rhs)
            ):
                sib = _leaf_sig(isnull_cls(col, True), base, connection)
                # clause.add(sibling, OR): connector mismatch wraps the
                # existing AND clause in a fresh OR node.
                clause = ("OR", False, (("AND", False, (sig,)), sib))
            else:
                sib = _leaf_sig(isnull_cls(col, False), base, connection)
                clause = ("AND", False, (sig, sib))
            if sib is None:
                return None
    return clause, votes


def _walk_level(items, connector, negated, parent_negated, n_children, ctx, base, connection):
    """One _add_q() level over spec items: (sigs, leafs, demoted) or None.

    Applies JoinPromoter's promote/demote for this level onto ctx's join
    types: under an effective OR, aliases not voted by every child promote
    to LOUTER; under effective AND (or a unanimous OR), a single vote
    demotes to INNER. Returns the demoted set - that's the needed_inner
    _add_q() hands back to its own parent."""
    cur_neg = parent_negated ^ negated
    effective = connector if not cur_neg else ("OR" if connector == "AND" else "AND")
    sigs, leafs, votes = [], [], {}
    for item in items:
        if isinstance(item[0], str):
            cconn, cneg, citems, cn = item
            sub = _walk_level(citems, cconn, cneg, cur_neg, cn, ctx, base, connection)
            if sub is None:
                return None
            csigs, cleafs, cvotes = sub
            for a in cvotes:
                votes[a] = votes.get(a, 0) + 1
            leafs.extend(cleafs)
            if csigs:
                _merge(sigs, connector, (cconn, cneg, csigs))
        else:
            out = _leaf_clause(item, cur_neg, ctx, base, connection)
            if out is None:
                return None
            clause, lvotes = out
            leafs.append(item)
            for a in lvotes:
                votes[a] = votes.get(a, 0) + 1
            if clause[2]:
                _merge(sigs, connector, clause)
    for alias, count in votes.items():
        if effective == "OR" and count < n_children and alias in ctx["jt"]:
            ctx["jt"][alias][1] = _LOUTER
    demoted = set()
    for alias, count in votes.items():
        if effective == "AND" or (effective == "OR" and count == n_children):
            if alias in ctx["jt"] and ctx["jt"][alias][1] is not None:
                ctx["jt"][alias][1] = _INNER
                demoted.add(alias)
    return sigs, leafs, demoted


def _lazy_build(lqs, connection):
    """(shape, leaf_specs) for the recorded ops, or _NO_SHAPE.

    shape is in _query_shape()'s exact format so the miss path can verify
    equality against the realized query's shape."""
    base = lqs.model._meta.db_table
    children = []
    leafs = []
    order_by = ()
    default_ordering = True
    standard_ordering = True
    low, high = 0, None
    # Join bookkeeping mirrors the real Query's pre-compile state:
    # - _lookup_joins is ASSIGNED (not accumulated) inside solve_lookup_type,
    #   once per kwarg - the last leaf-bearing kwarg's tables win.
    # - alias_map accumulates every lookup-bookkept alias across add_q calls.
    # - used_aliases marks the base + actually-emitted join aliases, and is
    #   CLEARED by each dict-form add_select_related() call (a `= True` or
    #   `= False` assignment - the select_related()/select_related(None)
    #   spellings - doesn't touch it).
    used = set()
    last_leaf_tables = ()
    default_cols = True
    values_select = ()
    selected = None
    vkind = None
    # {alias: [parent_alias, join_type, join_cols]} mirroring alias_map's
    # first-seen insertion order; join_type mutates under JoinPromoter.
    join_info = {base: [None, None, ()]}
    ctx = {"used": used, "jt": join_info}
    sr_names = []
    for op in lqs._lazy_ops:
        kind = op[0]
        if kind == "filter" or kind == "exclude":
            items = op[3]
            # add_q() re-demotes joins that were already INNER before the
            # call, whatever the promoter did inside.
            existing_inner = {
                a for a, info in join_info.items() if info[1] == _INNER
            }
            walked = _walk_level(
                items, "AND", kind == "exclude", False, len(items), ctx, base, connection
            )
            if walked is None:
                return _NO_SHAPE
            sigs, op_leafs, _demoted = walked
            if kind == "exclude":
                children.append(("AND", True, tuple(sigs)))
            else:
                children.extend(sigs)
            leafs.extend(op_leafs)
            for alias in existing_inner:
                join_info[alias][1] = _INNER
            if op_leafs:
                # solve_lookup_type assigns _lookup_joins per kwarg - the
                # last one's tables win.
                last_leaf_tables = op_leafs[-1][5]
        elif kind == "order_by":
            order_by = op[1]
            # add_ordering() only touches default_ordering when called empty.
            if not op[1]:
                default_ordering = False
        elif kind == "reverse":
            standard_ordering = not standard_ordering
        elif kind == "slice":
            low, high = _apply_limits(low, high, op[1], op[2])
        elif kind == "values" or kind == "values_list":
            fields = op[1]
            # set_values() rebinds everything: later ops replace earlier.
            default_cols = False
            values_select = fields or tuple(
                f.attname for f in lqs.model._meta.concrete_fields
            )
            selected = tuple(fields) if fields else None
            vkind = (
                ValuesKind.DICT
                if kind == "values"
                else (ValuesKind.FLAT if op[2] else ValuesKind.TUPLE)
            )
            # set_values() resolves the field names eagerly, re-marking
            # used_aliases from scratch like add_select_related does.
            used.clear()
            # Each relation field bookkeeps its related table's Join
            # (values() over 'author' records the FK join without SQL).
            for name in fields or values_select:
                field = (
                    lqs.model._meta.pk if name == "pk" else lqs.model._meta.get_field(name)
                )
                if field.is_relation and field.related_model is not None:
                    table = field.related_model._meta.db_table
                    if table not in join_info:
                        cols = _join_cols(field)
                        if cols is None:
                            return _NO_SHAPE
                        join_info[table] = [
                            base,
                            _LOUTER if _is_nullable(field) else _INNER,
                            cols,
                        ]
        elif kind == "select_related":
            sr_names.extend(op[1])
            used.clear()
        elif kind == "sr_clear":
            sr_names = []
    joined = tuple(dict.fromkeys((base, *last_leaf_tables))) if leafs else ()
    alias_map = tuple(
        (alias, parent, join_type, tuple(cols or ()))
        for alias, (parent, join_type, cols) in join_info.items()
    ) if leafs or vkind is not None else ()
    # select_related: stock's query.select_related is False, True (no-arg
    # call), or a nested dict built from the 'a__b' names.
    if not sr_names:
        sr = False
    else:
        sr = {}
        for name in sr_names:
            d = sr
            for part in name.split("__"):
                d = d.setdefault(part, {})
    shape = (
        default_cols,
        values_select,
        selected,
        (frozenset(), True),  # deferred_loading
        joined,  # _lookup_joins
        frozenset(used),  # used_aliases
        frozenset(),  # external_aliases
        ("AND", False, tuple(children)),
        order_by,
        tuple(getattr(lqs.model._meta, "ordering", None) or ()),
        default_ordering,
        standard_ordering,
        _sr_sig(sr),  # query.select_related
        alias_map,  # alias_map names
        low,
        high,
    )
    return shape, tuple(leafs), vkind


def _lazy_params(leaf_specs, compiler, connection):
    """_extract_params() over freshly re-instantiated leaf objects - a leaf
    must not be re-processed (process_rhs() can mutate rhs, e.g. UUID
    lookups wrap it in another Replace() every call)."""
    compiler = copy.copy(compiler)
    compiler.connection = connection
    params = []
    for spec in leaf_specs:
        leaf = _spec_leaf(spec)
        _, ps = compiler.compile(leaf)
        params.extend(ps)
    return params


def _lazy_fill(lqs, key, lazy_shape, leafs, connection):
    """Shape-miss path: replay the ops onto a real queryset, verify the lazy
    key reproduces _query_shape() and lazy params reproduce as_sql()'s
    params, then store Django's own (sql, spec, plan, compiler)."""
    qs = lqs._realize()
    real_shape = _query_shape(qs.query, connection)
    if real_shape is None or real_shape != lazy_shape:
        _LAZY_LEFT.add(key)
        return None
    if qs._iterable_class is ModelIterable:
        planned = _model_plan(MintModelIterable(qs))
        vkeys = None
    else:
        kind = _VALUES_KINDS.get(qs._iterable_class)
        if kind is None:
            return None
        it_cls, vkind = kind
        planned = _values_plan(it_cls(qs), vkind)
        vkeys = (vkind,)
    if isinstance(planned, str):
        return None
    if planned is None:
        # Provably-empty shapes can cache the empty answer; value-dependent
        # empties (in=[]) cannot.
        if _shape_matches_nothing(lazy_shape):
            _SHAPE_CACHE[key] = (None, None, None, None)
        return None
    if vkeys is None:
        spec, plan, compiler, compiled = planned
    else:
        keys, plan, compiler, compiled = planned
        spec = ("values", vkeys[0], keys)
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        params = _UNEXTRACTABLE
    if params is _UNEXTRACTABLE or not same_values(list(compiled[1]), params):
        _LAZY_LEFT.add(key)
        return None
    if len(_SHAPE_CACHE) >= _MAX_SHAPES:
        _SHAPE_CACHE.clear()
        _LAZY_LEFT.clear()
    entry = (compiled[0], spec, plan, compiler)
    _SHAPE_CACHE[key] = entry
    # _realize() latches onto the lqs, so later evals route through the
    # realized qs - shaped_compile() under the plain shape key for rows,
    # cached_compile()'s per-Query fingerprint for iterator(). Seed both
    # with the same compiler/sql rather than pay a second as_sql().
    _SHAPE_CACHE.setdefault((qs.model, key[1], real_shape), (compiler, compiled[0]))
    # Compiling mutates the query: select_related joins materialize into
    # alias_map during as_sql(). The latched _realized queryset therefore
    # reports a different shape on later evals - seed that key too.
    post_shape = _query_shape(qs.query, connection)
    if post_shape is not None and post_shape != real_shape:
        _SHAPE_CACHE.setdefault(
            (qs.model, key[1], post_shape), (compiler, compiled[0])
        )
    qs.query._dj_mint_compile = (
        key[1],
        _compile_fingerprint(qs.query),
        compiler,
        compiled,
    )
    return entry


def _lazy_entry(lqs, db):
    """(shape, leaf_specs, entry, connection) from the lazy cache, or _REALIZE
    to materialize. entry = (sql, spec, plan, compiler); sql is None when the
    shape can provably match nothing. `db` is resolved once by the caller -
    qs.db is a property that calls the router."""
    connection = connections[db]
    built = lqs._lazy_built
    if built is None:
        built = lqs._lazy_built = _lazy_build(lqs, connection)
    if built is _NO_SHAPE:
        return _REALIZE
    shape, leafs, vkind = built
    # _fetch_mode is qs-level state (not on the Query) that changes what the
    # cached spec hydrates (state.fetch_mode/peers tracking) - key on it.
    # vkind distinguishes values()/values_list()/flat, which share a shape.
    key = (lqs.model, db, "lazy", fetch_mode(lqs), vkind, shape)
    if key in _LAZY_LEFT:
        return _REALIZE
    entry = _SHAPE_CACHE.get(key)
    if entry is None:
        entry = _lazy_fill(lqs, key, shape, leafs, connection)
        if entry is None:
            return _REALIZE
    return shape, leafs, entry, connection


def _lazy_rows(lqs):
    """list(qs) via the lazy path, or _REALIZE."""
    resolved = _lazy_entry(lqs, lqs.db)
    if resolved is _REALIZE:
        return _REALIZE
    _shape, leafs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return []
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        return []
    compiler = copy.copy(compiler)
    compiler.connection = connection
    if isinstance(spec, tuple) and spec[0] == "values":
        return fetch_convert(
            spec[1],
            spec[2],
            plan.ops,
            plan.helpers,
            execute_native(
                compiler, (sql, tuple(params)), False, GET_ITERATOR_CHUNK_SIZE
            ),
        )
    return fetch_hydrate(
        spec,
        plan.ops,
        plan.helpers,
        execute_native(compiler, (sql, tuple(params)), False, GET_ITERATOR_CHUNK_SIZE),
    )


def _lazy_iter(lqs, db, chunk_size):
    """A generator for qs.iterator(), or None to materialize."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE:
        return None
    _shape, leafs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return iter(())
    try:
        params = _lazy_params(leafs, compiler, connection)
    except EmptyResultSet:
        return iter(())
    compiler = copy.copy(compiler)
    compiler.connection = connection
    compiled = (sql, tuple(params))

    def gen():
        if connection.features.can_use_chunked_reads:
            # Same as MintModelIterable's chunked branch: hydrate_iter owns
            # the fetchmany loop; the finally closes on abandonment because
            # RowIter.drop() can't touch Python during teardown.
            if isinstance(spec, tuple) and spec[0] == "values":
                it = convert_iter(
                    execute_native(compiler, compiled, True, chunk_size),
                    spec[1],
                    spec[2],
                    plan.ops,
                    plan.helpers,
                )
            else:
                it = hydrate_iter(
                    execute_native(compiler, compiled, True, chunk_size),
                    spec,
                    plan.ops,
                    plan.helpers,
                )
            try:
                yield from it
            finally:
                it.close()
        else:
            if isinstance(spec, tuple) and spec[0] == "values":
                yield from fetch_convert(
                    spec[1],
                    spec[2],
                    plan.ops,
                    plan.helpers,
                    execute_native(compiler, compiled, False, chunk_size),
                )
            else:
                yield from fetch_hydrate(
                    spec,
                    plan.ops,
                    plan.helpers,
                    execute_native(compiler, compiled, False, chunk_size),
                )

    return gen()


# Bare per-(model, db) compilers for process_rhs() on lazily-built leaves
# when no compiled plan exists yet (count/exists hits). .connection is
# re-bound per call by _lazy_params.
_PARAM_COMPILERS = {}


def _param_compiler(model, db):
    compiler = _PARAM_COMPILERS.get((model, db))
    if compiler is None:
        compiler = _PARAM_COMPILERS[model, db] = Query(model).get_compiler(using=db)
    return compiler


def _lazy_single(lqs, kind):
    """count()/exists() on a lazy qs via the shape cache - no Query, no
    get_aggregation() clone, no as_sql() on a hit.

    Miss: replay ops, verify lazy_shape[:8] == _query_shape()[:8], run the
    stock call under _QS_CAPTURE and verify lazily-derived params match
    Django's captured params. Mismatch → _LAZY_LEFT → materialize forever."""
    db = lqs.db
    connection = connections[db]
    built = lqs._lazy_built
    if built is None:
        built = lqs._lazy_built = _lazy_build(lqs, connection)
    qs = None
    if built is _NO_SHAPE:
        qs = lqs._realize()
        return qs.count() if kind == "count" else qs.exists()
    shape, leafs, _vkind = built
    if kind == "count":
        if shape[-2] or shape[-1] is not None:
            # Sliced counts wrap in an aggregate subquery - stock machinery.
            return _STOCK_COUNT(lqs._realize())
        key = (lqs.model, db, "count", shape[:8])
        prefix_exprs = ()
        empty = 0
        stock = _STOCK_COUNT
    else:
        key = (lqs.model, db, "exists", shape[:8] + shape[-2:])
        prefix_exprs = (Value(1),)
        empty = False
        stock = _STOCK_EXISTS
    if key not in _LAZY_LEFT:
        entry = _SHAPE_CACHE.get(key)
        if entry is _LEFT_TO_DJANGO:
            return stock(lqs._realize())
        if entry is not None:
            if entry[0] is None:
                return empty
            prefix = _prefix_params(prefix_exprs, connection)
            if prefix is _UNEXTRACTABLE:
                return stock(lqs._realize())
            try:
                params = prefix + _lazy_params(leafs, _param_compiler(lqs.model, db), connection)
            except EmptyResultSet:
                return empty
            val = _fetch_one(connection, entry[0], tuple(params))
            if kind == "exists":
                return bool(val)
            return val[0] if val else 0
        # Miss: verify the lazy shape against the realized query, then
        # capture stock's SQL the same way _single_capture() does.
        qs = lqs._realize()
        real_shape = _query_shape(qs.query, connection)
        if real_shape is not None and real_shape[:8] == shape[:8]:
            cap = {}
            _QS_CAPTURE.current = cap
            try:
                result = stock(qs)
            finally:
                _QS_CAPTURE.current = None
            if cap:
                prefix = _prefix_params(prefix_exprs, connection)
                try:
                    extracted = (
                        _UNEXTRACTABLE
                        if prefix is _UNEXTRACTABLE
                        else prefix
                        + _lazy_params(leafs, _param_compiler(lqs.model, db), connection)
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
                        _LAZY_LEFT.clear()
                    _SHAPE_CACHE[key] = (cap["sql"],)
                else:
                    _LAZY_LEFT.add(key)
            elif _shape_matches_nothing(shape):
                if len(_SHAPE_CACHE) >= _MAX_SHAPES:
                    _SHAPE_CACHE.clear()
                    _LAZY_LEFT.clear()
                _SHAPE_CACHE[key] = (None,)
            else:
                # mint_execute_sql never captured - it's unpatched or the
                # inner query isn't SINGLE-shapeable; either way this key
                # can never hit, so don't pay the verify again.
                _LAZY_LEFT.add(key)
            return result
        _LAZY_LEFT.add(key)
    qs = qs if qs is not None else lqs._realize()
    return qs.count() if kind == "count" else qs.exists()


class LazyQuerySet(QuerySet):
    """A QuerySet that records whitelisted ops instead of building a Query.

    Constructed either lazily (base queryset + op tuple) or clone-style
    (model=/query=/using=/hints= kwargs, e.g. deepcopy()), in which case it
    materializes immediately. Every method not overridden here works because
    .query and _chain()/_clone() materialize transparently.
    """

    def __init__(self, base=None, ops=(), model=None, query=None, using=None, hints=None):
        if base is None:
            # Clone-style construction: stand up a fully materialized qs.
            self._lazy_base = None
            self._lazy_ops = ()
            self._lazy_built = None
            self._lazy_query = query
            self._realized = (
                QuerySet(model=model, query=query, using=using, hints=hints)
                if model is not None
                else None
            )
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._result_cache = None
            self._sticky_filter = False
            self._for_write = False
            self._cloning_enabled = True
            self._prefetch_related_lookups = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._fetch_mode = None
            self._defer_next_filter = False
            return
        self._lazy_base = base
        self._lazy_ops = ops
        self._lazy_built = None
        self._lazy_query = None
        self._realized = None
        self.model = base.model
        self._db = base._db
        self._hints = base._hints
        self._result_cache = None
        self._sticky_filter = getattr(base, "_sticky_filter", False)
        self._for_write = base._for_write
        self._cloning_enabled = getattr(base, "_cloning_enabled", True)
        self._defer_next_filter = getattr(base, "_defer_next_filter", False)
        self._prefetch_related_lookups = ()
        self._prefetch_done = False
        self._known_related_objects = getattr(base, "_known_related_objects", {})
        self._iterable_class = base._iterable_class
        self._fields = getattr(base, "_fields", None)
        self._fetch_mode = getattr(base, "_fetch_mode", None)
        # values()/values_list() ops determine the iterable class; the chain
        # always builds on _lazy_base (the pristine qs), so derive from ops.
        for op in ops:
            if op[0] == "values":
                self._fields = op[1]
                self._iterable_class = ValuesIterable
            elif op[0] == "values_list":
                self._fields = op[1]
                self._iterable_class = (
                    FlatValuesListIterable if op[2] else ValuesListIterable
                )

    @property
    def query(self):
        if self._lazy_query is None:
            self._lazy_query = self._realize().query
            if self._result_cache is not None and all(
                self._lazy_query.alias_refcount[a] == 0 for a in self._lazy_query.alias_map
            ):
                # The lazy eval skipped compiling entirely; mint's hit path
                # leaves the same bookkeeping as_sql() would (shaped_compile
                # replays get_initial_alias() identically).
                self._lazy_query.get_initial_alias()
        return self._lazy_query

    @query.setter
    def query(self, q):
        self._lazy_query = q

    def _realize(self):
        """Replay the recorded ops onto a real queryset."""
        if self._realized is None:
            if self._lazy_base is None:
                self._realized = QuerySet(model=self.model, query=self._lazy_query, using=self._db)
                return self._realized
            qs = self._lazy_base
            for op in self._lazy_ops:
                kind = op[0]
                if kind == "filter":
                    qs = _STOCK_FILTER(qs, *op[1], **op[2])
                elif kind == "exclude":
                    qs = _STOCK_EXCLUDE(qs, *op[1], **op[2])
                elif kind == "order_by":
                    qs = _STOCK_ORDER_BY(qs, *op[1])
                elif kind == "slice":
                    qs = _STOCK_GETITEM(qs, slice(op[1], op[2]))
                elif kind == "reverse":
                    qs = _STOCK_REVERSE(qs)
                elif kind == "values":
                    qs = _STOCK_VALUES(qs, *op[1])
                elif kind == "values_list":
                    qs = _STOCK_VALUES_LIST(qs, *op[1], flat=op[2], named=op[3])
                elif kind == "select_related":
                    qs = _STOCK_SELECT_RELATED(qs, *op[1])
                elif kind == "sr_clear":
                    qs = _STOCK_SELECT_RELATED(qs, None)
            # State mutated on this lazy qs itself (e.g. related descriptors
            # assign qs._fetch_mode after get_queryset()) must survive into
            # the realized chain the same way _clone() copies it forward.
            qs._fetch_mode = self._fetch_mode
            qs._known_related_objects = self._known_related_objects
            qs._prefetch_related_lookups = self._prefetch_related_lookups
            qs._fields = self._fields
            qs._for_write = self._for_write
            qs._db = self._db
            qs._hints = self._hints
            qs._iterable_class = self._iterable_class
            qs._sticky_filter = self._sticky_filter
            qs._defer_next_filter = self._defer_next_filter
            self._realized = qs
        return self._realized

    def _chain(self):
        return self._realize()._chain()

    def _clone(self):
        return self._realize()._clone()

    def __getattr__(self, name):
        # Forward anything not defined on LazyQuerySet itself (e.g. methods
        # on a custom QuerySet subclass the base was built from) to the
        # realized queryset. Guard our own internals so attribute probing
        # before __init__ completes can't recurse into _realize().
        if name.startswith("_lazy_") or name == "_realized":
            raise AttributeError(name)
        return getattr(self._realize(), name)

    @property
    def ordered(self):
        """query.ordered without materializing: order_by() ops replace, and
        an empty order_by() drops default ordering (else Meta.ordering
        decides)."""
        if self._realized is not None:
            return self._realized.ordered
        order_by = ()
        default_ordering = True
        for op in self._lazy_ops:
            if op[0] == "order_by":
                order_by = op[1]
                if not op[1]:
                    default_ordering = False
        return bool(order_by or (default_ordering and (self.model._meta.ordering or ())))

    def _fetch_all(self):
        if self._result_cache is None:
            # Once materialized (or externally mutated through .query), the
            # realized queryset is authoritative.
            rows = _REALIZE if self._realized is not None else _lazy_rows(self)
            if rows is _REALIZE:
                qs = self._realize()
                qs._fetch_all()
                self.__dict__.update(qs.__dict__)
                self._lazy_query = qs.query
            else:
                self._result_cache = rows
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()

    def iterator(self, chunk_size=None):
        if chunk_size is None:
            if self._prefetch_related_lookups:
                raise ValueError(
                    "chunk_size must be provided when using QuerySet.iterator() after "
                    "prefetch_related()."
                )
        elif chunk_size <= 0:
            raise ValueError("Chunk size must be strictly positive.")
        db = self.db
        use_chunked_fetch = not connections[db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
        if chunk_size is None:
            chunk_size = GET_ITERATOR_CHUNK_SIZE
        if self._realized is None and use_chunked_fetch:
            it = _lazy_iter(self, db, chunk_size)
            if it is not None:
                return it
        return self._realize().iterator(chunk_size)

    def count(self):
        if self._result_cache is not None:
            return len(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "count")
        return self._realized.count()

    def exists(self):
        if self._result_cache is not None:
            return bool(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "exists")
        return self._realized.exists()

    def values(self, *fields, **expressions):
        if self._realized is not None:
            return _STOCK_VALUES(self._realize(), *fields, **expressions)
        if not self._cloning_enabled:
            target = self._realize()
            return _STOCK_VALUES(target, *fields, **expressions)
        if expressions:
            # values(**expr) annotates - out of lazy scope.
            return _STOCK_VALUES(self._realize(), *fields, **expressions)
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES(self._realize(), *fields)
        lqs = LazyQuerySet(self._lazy_base, self._lazy_ops + (("values", fields),))
        lqs._fields = fields
        lqs._iterable_class = ValuesIterable
        return lqs

    def values_list(self, *fields, flat=False, named=False):
        if flat and named:
            raise TypeError("'flat' and 'named' can't be used together.")
        if flat and len(fields) != 1:
            if len(fields) > 1:
                raise TypeError(
                    "'flat' is not valid when values_list is called with more than one field."
                )
            # flat with no fields warns at call time and defaults to the
            # first concrete field - let stock produce both.
            return _STOCK_VALUES_LIST(self._realize(), flat=flat)
        if self._realized is not None:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        if not self._cloning_enabled:
            target = self._realize()
            return _STOCK_VALUES_LIST(target, *fields, flat=flat, named=named)
        if named or any(hasattr(f, "resolve_expression") for f in fields):
            # NamedValuesListIterable / expression fields: not mint iterables.
            return _STOCK_VALUES_LIST(
                self._realize(), *fields, flat=flat, named=named
            )
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat)
        lqs = LazyQuerySet(
            self._lazy_base, self._lazy_ops + (("values_list", fields, flat, named),)
        )
        lqs._fields = fields
        lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
        return lqs

    def select_related(self, *fields):
        # select_related() is allowed after slicing (unlike filter/order_by).
        if not self._cloning_enabled:
            q = self.query
            if fields == (None,):
                q.select_related = False
            elif fields:
                q.add_select_related(*fields)
            else:
                q.select_related = True
            return self
        if not fields:
            # select_related() with no args is deprecated and must warn at
            # call time - realize and let stock emit it.
            return self._realize().select_related(*fields)
        if self._realized is not None:
            return self._realized.select_related(*fields)
        op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
        return LazyQuerySet(self._lazy_base, self._lazy_ops + (op,))

    def all(self):
        if self._realized is None:
            return LazyQuerySet(self._lazy_base, self._lazy_ops)
        return self._realized.all()

    def __getitem__(self, k):
        if not isinstance(k, (int, slice)):
            raise TypeError(f"QuerySet indices must be integers or slices, not {type(k).__name__}.")
        if (isinstance(k, int) and k < 0) or (
            isinstance(k, slice)
            and ((k.start is not None and k.start < 0) or (k.stop is not None and k.stop < 0))
        ):
            raise ValueError("Negative indexing is not supported.")
        if self._result_cache is not None:
            return self._result_cache[k]
        if self._realized is not None:
            return self._realized[k]
        if isinstance(k, slice) and k.step is None:
            return LazyQuerySet(self._lazy_base, self._lazy_ops + (("slice", k.start, k.stop),))
        return self._realize()[k]

    def __repr__(self):
        # Stock semantics: slice self (hits _result_cache when evaluated) and
        # report the wrapped queryset's class name.
        data = list(self[: REPR_OUTPUT_SIZE + 1])
        if len(data) > REPR_OUTPUT_SIZE:
            data[-1] = "...(remaining elements truncated)..."
        cls = self._lazy_base if self._lazy_base is not None else self._realize()
        return f"<{cls.__class__.__name__} {data!r}>"

    def __reduce__(self):
        return self._realize().__reduce__()

    def __deepcopy__(self, memo):
        return self._realize().__deepcopy__(memo)


def mint_filter(self, *args, **kwargs):
    return _lazy_or_stock(self, "filter", _STOCK_FILTER, args, kwargs)


def mint_exclude(self, *args, **kwargs):
    return _lazy_or_stock(self, "exclude", _STOCK_EXCLUDE, args, kwargs)


def _lazy_or_stock(qs, kind, stock, args, kwargs):
    # A queryset in the deferred-filter pipeline (related_descriptors) or
    # with cloning disabled keeps stock semantics; flags travel to the
    # realized object for the call.
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if not qs._cloning_enabled:
            # Cloning-disabled filter mutates self's query and returns self.
            q = Q(*args, **kwargs)
            qs.query.add_q(~q if kind == "exclude" else q)
            return qs
        if qs._realized is not None:
            return stock(qs._realize(), *args, **kwargs)
        sliced = _ops_sliced(qs._lazy_ops)
        clean = True
    else:
        if not qs._cloning_enabled:
            return stock(qs, *args, **kwargs)
        sliced = qs.query.is_sliced
        clean = _base_is_clean(qs)
    if (args or kwargs) and sliced:
        raise TypeError("Cannot filter a query once a slice has been taken.")
    resolved = _resolve_specs(qs.model, kwargs) if kwargs else ((), dict(kwargs))
    ok = resolved is not None
    if ok:
        q_items = []
        for arg in args:
            if not isinstance(arg, Q):
                ok = False
                break
            tree = _resolve_q(qs.model, arg)
            if tree is None:
                ok = False
                break
            q_items.append(tree)
    if not ok or not clean:
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        return stock(target, *args, **kwargs)
    specs, norm_kwargs = resolved
    op = (kind, args, norm_kwargs, tuple(q_items) + tuple(specs))
    if isinstance(qs, LazyQuerySet):
        return LazyQuerySet(qs._lazy_base, qs._lazy_ops + (op,))
    return LazyQuerySet(qs, (op,))


def mint_order_by(self, *field_names):
    if isinstance(self, LazyQuerySet):
        if not self._cloning_enabled:
            # Mutate self like stock's no-clone _chain().
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reorder a query once a slice has been taken.")
            self.query.clear_ordering(force=True, clear_default=False)
            self.query.add_ordering(*field_names)
            return self
        if self._realized is not None:
            return _STOCK_ORDER_BY(self._realize(), *field_names)
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reorder a query once a slice has been taken.")
        if _order_fields_lazy_ok(self, field_names):
            return LazyQuerySet(
                self._lazy_base, self._lazy_ops + (("order_by", tuple(field_names)),)
            )
        return _STOCK_ORDER_BY(self._realize(), *field_names)
    if self.query.is_sliced:
        raise TypeError("Cannot reorder a query once a slice has been taken.")
    if _order_fields_lazy_ok(self, field_names) and _base_is_clean(self):
        return LazyQuerySet(self, (("order_by", tuple(field_names)),))
    return _STOCK_ORDER_BY(self, *field_names)


def _order_fields_lazy_ok(qs, field_names):
    """Strings that resolve to model fields - 'pk' included. Joins,
    transforms and expressions take the stock path, where ordering-invalid
    names raise the canonical FieldError."""
    for name in field_names:
        if not isinstance(name, str):
            return False
        bare = name.removeprefix("-")
        if bare == "?":
            continue
        parts = bare.split("__")
        try:
            field = qs.model._meta.pk if parts[0] == "pk" else qs.model._meta.get_field(parts[0])
        except Exception:
            return False
        if getattr(field, "is_relation", False) or len(parts) > 1:
            return False
    return True


def mint_select_related(self, *fields):
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.select_related(self, *fields)
    if not self._cloning_enabled:
        return _STOCK_SELECT_RELATED(self, *fields)
    if not fields:
        # Deprecated spelling: stock emits the warning at call time.
        return _STOCK_SELECT_RELATED(self, *fields)
    op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
    if _base_is_clean(self):
        return LazyQuerySet(self, (op,))
    return _STOCK_SELECT_RELATED(self, *fields)


def mint_reverse(self):
    if isinstance(self, LazyQuerySet):
        if not self._cloning_enabled:
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reverse a query once a slice has been taken.")
            self.query.standard_ordering = not self.query.standard_ordering
            return self
        if self._realized is not None:
            return _STOCK_REVERSE(self._realize())
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reverse a query once a slice has been taken.")
        return LazyQuerySet(self._lazy_base, self._lazy_ops + (("reverse",),))
    if self.query.is_sliced:
        raise TypeError("Cannot reverse a query once a slice has been taken.")
    if _base_is_clean(self):
        return LazyQuerySet(self, (("reverse",),))
    return _STOCK_REVERSE(self)


def mint_getitem(self, k):
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.__getitem__(self, k)
    if not isinstance(k, (int, slice)) or self._result_cache is not None:
        return _STOCK_GETITEM(self, k)
    if (
        isinstance(k, slice)
        and k.step is None
        and (k.start is None or k.start >= 0)
        and (k.stop is None or k.stop >= 0)
        and _base_is_clean(self)
    ):
        return LazyQuerySet(self, (("slice", k.start, k.stop),))
    return _STOCK_GETITEM(self, k)


def _name_like(fn, stock, name):
    # Manager methods are created via @wraps() on the QuerySet method;
    # introspection (and tests asserting __name__ parity) must see stock's.
    fn.__name__ = name
    fn.__qualname__ = f"QuerySet.{name}"
    fn.__doc__ = stock.__doc__
    return fn


def mint_values(self, *fields, **expressions):
    if isinstance(self, LazyQuerySet):
        return self.values(*fields, **expressions)
    if expressions or not _base_is_clean(self):
        return _STOCK_VALUES(self, *fields, **expressions)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES(self, *fields)
    lqs = LazyQuerySet(self, (("values", fields),))
    lqs._fields = fields
    lqs._iterable_class = ValuesIterable
    return lqs


def mint_values_list(self, *fields, flat=False, named=False):
    if flat and named:
        raise TypeError("'flat' and 'named' can't be used together.")
    if flat and len(fields) != 1:
        if len(fields) > 1:
            raise TypeError(
                "'flat' is not valid when values_list is called with more than one field."
            )
        # flat with no fields warns at call time and defaults to the first
        # concrete field - stock produces both the warning and the default.
        target = self._realize() if isinstance(self, LazyQuerySet) else self
        return _STOCK_VALUES_LIST(target, flat=flat)
    if isinstance(self, LazyQuerySet):
        return self.values_list(*fields, flat=flat, named=named)
    if named or any(hasattr(f, "resolve_expression") for f in fields):
        return _STOCK_VALUES_LIST(self, *fields, flat=flat, named=named)
    if not _base_is_clean(self):
        return _STOCK_VALUES_LIST(self, *fields, flat=flat, named=named)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES_LIST(self, *fields, flat=flat)
    lqs = LazyQuerySet(self, (("values_list", fields, flat, named),))
    lqs._fields = fields
    lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    return lqs


def install_lazy():
    QuerySet.filter = _name_like(mint_filter, _STOCK_FILTER, "filter")
    QuerySet.exclude = _name_like(mint_exclude, _STOCK_EXCLUDE, "exclude")
    QuerySet.order_by = _name_like(mint_order_by, _STOCK_ORDER_BY, "order_by")
    QuerySet.reverse = _name_like(mint_reverse, _STOCK_REVERSE, "reverse")
    QuerySet.__getitem__ = _name_like(mint_getitem, _STOCK_GETITEM, "__getitem__")
    QuerySet.select_related = _name_like(
        mint_select_related, _STOCK_SELECT_RELATED, "select_related"
    )
    QuerySet.values = _name_like(mint_values, _STOCK_VALUES, "values")
    QuerySet.values_list = _name_like(
        mint_values_list, _STOCK_VALUES_LIST, "values_list"
    )


def uninstall_lazy():
    QuerySet.filter = _STOCK_FILTER
    QuerySet.exclude = _STOCK_EXCLUDE
    QuerySet.order_by = _STOCK_ORDER_BY
    QuerySet.reverse = _STOCK_REVERSE
    QuerySet.__getitem__ = _STOCK_GETITEM
    QuerySet.select_related = _STOCK_SELECT_RELATED
    QuerySet.values = _STOCK_VALUES
    QuerySet.values_list = _STOCK_VALUES_LIST
