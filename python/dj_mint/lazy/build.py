"""Recorded ops -> the shape query_shape() would give the real Query, without building one."""

from django.db.models.lookups import In, IsNull
from django.db.models.query import FlatValuesListIterable, ValuesIterable, ValuesListIterable

from ..cache import SeenSet, ShapeCache
from ..iterables import (
    MintFlatValuesListIterable,
    MintValuesIterable,
    MintValuesListIterable,
    ValuesKind,
)
from ..shape import BAD_DETAIL, leaf_sig, lookup_detail, query_shape, select_exprs, sr_sig
from .keys import _MISS, _expr_key, _param_vkey
from .resolve import (
    _AGGREF_EMIT,
    _apply_limits,
    _is_nullable,
    _iter_specs,
    _join_cols,
    _plain_value_types,
    _pure_accessors,
    _spec_leaf,
)

_NO_SHAPE = object()
# _lazy_built()/_lazy_entry(): the chain's first sight (cache.SeenSet). Realize it, and run it
# on the plain path: the second sight builds and fills, so nothing reads a shape walked now.
_UNSEEN = object()
_VALUES_KINDS = {
    ValuesIterable: (MintValuesIterable, ValuesKind.DICT),
    ValuesListIterable: (MintValuesListIterable, ValuesKind.TUPLE),
    FlatValuesListIterable: (MintFlatValuesListIterable, ValuesKind.FLAT),
}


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
    """(clause, votes, emitted_aliases) for one leaf spec, or None.

    clause is the (connector, negated, sigs) node _add_q() would append;
    votes are the join aliases build_filter reports as needed_inner (empty
    for require_outer lookups - isnull/negated - which keep their creation
    join type). emitted_aliases are the leaf's join aliases pre-trim - what
    _lookup_joins records. Mutates ctx bookkeeping in call order."""
    (lookup_cls, col, _transforms, hops, active_n, _of, _rel), value = spec
    jt = ctx["jt"]
    tm = ctx["tm"]
    used = ctx["used"]
    isnull = issubclass(lookup_cls, IsNull)
    if cur_neg and any(m2m for _t, _f, _d, m2m, _c in hops):
        # Under negation allow_many=False -> MultiJoin -> split_exclude()
        # builds a pk-subquery the lazy where-sig doesn't reproduce.
        return None
    # setup_joins()/table_alias(): reuse picks the most recent alias whose
    # join matches (parent, join_field) - m2m joins only reuse aliases
    # inside can_reuse (used_aliases). Fresh joins take the free table name
    # or "T%d" % len(alias_map)+1 on collision.
    parent = base
    emitted_aliases = []
    for table, jfield, direct, m2m, cols in hops:
        alias = None
        for a, info in jt.items():
            if a != base and info[0] == parent and info[3] is jfield and (not m2m or a in used):
                alias = a  # keep scanning - Django takes the last match
        if alias is None:
            if table in tm:
                alias = f"T{len(jt) + 1}"
                tm[table].append(alias)
            else:
                alias = table
                tm[table] = [alias]
            jt[alias] = [
                parent,
                _LOUTER
                if (not direct or jt[parent][1] == _LOUTER or _is_nullable(jfield))
                else _INNER,
                cols,
                jfield,
            ]
        emitted_aliases.append(alias)
        parent = alias
    resolved = emitted_aliases[active_n - 1] if active_n else base
    if resolved != col.alias:
        try:
            col = col.target.get_col(resolved, col.output_field)
        except Exception:  # noqa: BLE001 - get_col() is user-extensible: stock decides
            return None
    used.add(base)
    used.update(emitted_aliases[:active_n])
    used.add(resolved)
    try:
        leaf = _spec_leaf(spec, col)
    except Exception:  # noqa: BLE001 - lookup ctors are user code; see below
        # A memoized struct hit a value the lookup ctor rejects - the
        # resolution memo keys on value type, not content.
        return None
    sig = leaf_sig(leaf, base, connection)
    if sig is None:
        return None
    # build_filter()'s require_outer: isnull=True and every lookup under a
    # negated context withholds its joins from the inner-join votes.
    rhs = getattr(leaf, "rhs", value)
    require_outer = (isnull and rhs is True and not cur_neg) or (
        cur_neg and (not isnull or rhs is False) and rhs is not None
    )
    votes = () if require_outer else set(emitted_aliases)
    clause = ("AND", False, (sig,))
    if cur_neg and (not isnull or rhs is False) and rhs is not None:
        # Negated lookups on a nullable target - or one reached through a
        # LOUTER join - gain a sibling IS NULL leaf so NOT(col != v) keeps
        # NULL rows unselected, matching Django's NULL handling.
        louter = resolved != base and jt.get(resolved, (None,))[1] == _LOUTER
        if _is_nullable(col.output_field) or louter:
            if not _pure_accessors(col.output_field):
                return None
            isnull_cls = col.output_field.get_lookup("isnull")
            if (
                isinstance(leaf, In)
                and isinstance(rhs, (list, tuple, set, frozenset))
                and any(v is None for v in rhs)
            ):
                sib = leaf_sig(isnull_cls(col, True), base, connection)
                # clause.add(sibling, OR): connector mismatch wraps the
                # existing AND clause in a fresh OR node.
                clause = ("OR", False, (("AND", False, (sig,)), sib))
            else:
                sib = leaf_sig(isnull_cls(col, False), base, connection)
                clause = ("AND", False, (sig, sib))
            if sib is None:
                return None
    return clause, votes, emitted_aliases


def _walk_level(items, connector, negated, parent_negated, n_children, ctx, base, connection):
    """One _add_q() level over spec items: (sigs, leafs, demoted) or None.

    Applies JoinPromoter's promote/demote for this level onto ctx's join
    types: under an effective OR, aliases not voted by every child promote
    to LOUTER; under effective AND (or a unanimous OR), a single vote
    demotes to INNER. Returns the demoted set - that's the needed_inner
    _add_q() hands back to its own parent."""
    cur_neg = parent_negated ^ negated
    effective = connector if not cur_neg else ("OR" if connector == "AND" else "AND")
    sigs, leafs, votes, emitted = [], [], {}, []
    for item in items:
        if isinstance(item[0], str):
            cconn, cneg, citems, cn = item
            sub = _walk_level(citems, cconn, cneg, cur_neg, cn, ctx, base, connection)
            if sub is None:
                return None
            csigs, cleafs, cvotes, cemitted = sub
            for a in cvotes:
                votes[a] = votes.get(a, 0) + 1
            leafs.extend(cleafs)
            emitted.extend(cemitted)
            if csigs:
                _merge(sigs, connector, (cconn, cneg, csigs))
        else:
            out = _leaf_clause(item, cur_neg, ctx, base, connection)
            if out is None:
                return None
            clause, lvotes, ea = out
            leafs.append(item)
            emitted.append(ea)
            for a in lvotes:
                votes[a] = votes.get(a, 0) + 1
            if clause[2]:
                _merge(sigs, connector, clause)
    for alias, count in votes.items():
        if effective == "OR" and count < n_children and alias in ctx["jt"]:
            ctx["jt"][alias][1] = _LOUTER
    demoted = set()
    for alias, count in votes.items():
        if (
            (effective == "AND" or (effective == "OR" and count == n_children))
            and alias in ctx["jt"]
            and ctx["jt"][alias][1] is not None
        ):
            ctx["jt"][alias][1] = _INNER
            demoted.add(alias)
    return sigs, leafs, demoted, emitted


def _lazy_build(lqs, connection):
    """(shape, leaf_specs) for the recorded ops, or _NO_SHAPE.

    shape is in query_shape()'s exact format so the miss path can verify
    equality against the realized query's shape."""
    if any(op[0] == "annotate" for op in lqs._lazy_ops):
        return _lazy_build_ann(lqs, connection)
    base = lqs.model._meta.db_table
    children = []
    leafs = []
    order_by = ()
    default_ordering = True
    standard_ordering = True
    low, high = 0, None
    distinct = False
    deferred = (frozenset(), True)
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
    # {alias: [parent_alias, join_type, join_cols, join_field]} mirroring
    # alias_map's first-seen insertion order; join_type mutates under
    # JoinPromoter. tm is table_map - table -> aliases - for the free-name
    # vs T%d alias naming rule.
    # alias -> [parent, join_type, join_cols, join_field]; mutated in place below
    join_info: dict[str, list] = {base: [None, None, (), None]}
    ctx = {"used": used, "jt": join_info, "tm": {base: [base]}}
    sr_names = []
    for op in lqs._lazy_ops:
        kind = op[0]
        # Every queryset op clones through Query.chain(), which resets used_aliases (the
        # filter_is_sticky escape hatch is excluded by _lazy_class_for). Aliases marked by an
        # earlier op are therefore invisible to the next one's join reuse, and to the final
        # shape: filter(a).order_by()[:3] ends with an *empty* set.
        used.clear()
        if kind == "filter" or kind == "exclude":
            items = op[3]
            # add_q() re-demotes joins that were already INNER before the
            # call, whatever the promoter did inside.
            existing_inner = {a for a, info in join_info.items() if info[1] == _INNER}
            walked = _walk_level(
                items, "AND", kind == "exclude", False, len(items), ctx, base, connection
            )
            if walked is None:
                return _NO_SHAPE
            sigs, op_leafs, _demoted, op_emitted = walked
            if kind == "exclude":
                children.append(("AND", True, tuple(sigs)))
            else:
                children.extend(sigs)
            leafs.extend(op_leafs)
            for alias in existing_inner:
                join_info[alias][1] = _INNER
            if op_leafs:
                # solve_lookup_type assigns _lookup_joins per kwarg - the
                # last one's join aliases win.
                last_leaf_tables = op_emitted[-1]
        elif kind == "order_by":
            order_by = op[1]
            # add_ordering() only touches default_ordering when called empty.
            if not op[1]:
                default_ordering = False
        elif kind == "reverse":
            standard_ordering = not standard_ordering
        elif kind == "distinct":
            distinct = True
        elif kind == "only" or kind == "defer":
            if deferred != (frozenset(), True):
                return _NO_SHAPE  # a second deferral merges with the first: stock's job
            pk = lqs.model._meta.pk.name
            names = frozenset(pk if n == "pk" else n for n in op[1])
            deferred = (names, False) if kind == "only" else (names, True)
        elif kind == "slice":
            low, high = _apply_limits(low, high, op[1], op[2])
        elif kind == "values" or kind == "values_list":
            fields = op[1]
            # set_values() rebinds everything: later ops replace earlier.
            default_cols = False
            deferred = (frozenset(), True)
            values_select = fields or tuple(f.attname for f in lqs.model._meta.concrete_fields)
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
                field = lqs.model._meta.pk if name == "pk" else lqs.model._meta.get_field(name)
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
                            field,
                        ]
                        ctx["tm"].setdefault(table, []).append(table)
        elif kind == "select_related":
            sr_names.extend(op[1])
            used.clear()
        elif kind == "sr_clear":
            sr_names = []
    joined = tuple(dict.fromkeys((base, *last_leaf_tables))) if leafs else ()
    alias_map = (
        tuple(
            (alias, parent, join_type, tuple(cols or ()))
            for alias, (parent, join_type, cols, _jf) in join_info.items()
        )
        if leafs or vkind is not None
        else ()
    )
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
        deferred,  # deferred_loading
        joined,  # _lookup_joins
        frozenset(used),  # used_aliases
        frozenset(),  # external_aliases
        ("AND", False, tuple(children)),
        order_by,
        tuple(getattr(lqs.model._meta, "ordering", None) or ()),
        default_ordering,
        standard_ordering,
        sr_sig(sr),  # query.select_related
        alias_map,  # alias_map names
        (),  # ann_sig: annotate-bearing chains go through _lazy_build_ann
        None,  # group_sig: group_by stays unset without annotations
        distinct,
        low,
        high,
    )
    return shape, tuple(leafs), vkind, ()


def _lazy_build_ann(lqs, connection):
    """(shape, leaf_specs, vkind, ann_exprs) for annotate-bearing chains.

    add_annotation()'s bookkeeping (LOUTER join promotion, alias refcounts,
    group_by, annotation masks) is deep enough that replaying the ops onto
    the real queryset once - memoized through _BUILD_MEMO like every other
    build - is both cheaper and more faithful than mirroring it. The shape
    comes from the REAL query, so _lazy_fill()'s real_shape == lazy_shape
    check holds trivially; ann_exprs are the resolved select-clause
    expressions in as_sql() emission order for _lazy_params()."""
    qs = lqs._realize()
    shape = query_shape(qs.query, connection)
    if shape is None:
        return _NO_SHAPE
    # Select-clause exprs in get_select() emission order: annotations plus
    # whatever values() put in query.select - _lazy_params() compiles them
    # for the params that precede the where tree's.
    ann_exprs = tuple(select_exprs(qs.query))
    kind = _VALUES_KINDS.get(qs._iterable_class)
    return (
        shape,
        _ops_leafs_ann(lqs._lazy_ops),
        kind[1] if kind is not None else None,
        ann_exprs,
    )


# (model, db, ops_sig) -> (shape, vkind) | _NO_SHAPE. _lazy_build() output is
# a pure function of the ops' structure; memoizing it skips the bookkeeping
# walk on every same-structure chain.
_BUILD_MEMO = ShapeCache()
# Build keys seen once and not yet built (second-sight admission, see cache.SHAPE_SEEN). A memo, not
# a shape cache: ops signatures carry value details.
_BUILD_SEEN = SeenSet()


# (struct, db alias, exact value key) -> _spec_detail(). The detail is a pure function of the
# lookup class, the lhs output field, the raw value (get_prep_value() classification) and the
# backend's integer ranges; the value key is exact (_param_vkey), so values that merely compare
# equal (1 / 1.0 / True) never share a detail.
_DETAIL_MEMO = ShapeCache()


def _spec_detail(struct, value, connection):
    """leaf_sig()'s detail for a spec: the same (lookup class, lhs output
    field, rhs) inputs, without constructing the leaf - plus the None-in-rhs
    flag _leaf_clause()'s negated-In sibling rule keys on (dedupe drops
    Nones, so the bare detail can't distinguish in=[1] from in=[1,None])."""
    try:
        dkey = (struct, connection.alias, _param_vkey(value, struct[1]))
        detail = _DETAIL_MEMO.get(dkey, _MISS)
    except TypeError:
        dkey = None
        detail = _MISS
    if detail is not _MISS:
        return detail
    if struct[0] is In and type(value) in (list, tuple) and len(value) > 8:
        plain = _plain_value_types(struct)  # long `in` lists: skip a per-item prep
    else:
        plain = frozenset()
    detail = lookup_detail(struct[0], struct[5], value, connection, prepped=False, plain=plain)
    if detail is not BAD_DETAIL and detail and detail[0] == "in" and any(v is None for v in value):
        detail = (*detail, True)
    if dkey is not None:
        _DETAIL_MEMO.put(dkey, detail)
    return detail


def _items_sig(items, connection):
    """Structural signature of a spec tree's items: (struct, detail) per
    leaf, (connector, negated, children-sig, n_children) per subtree."""
    sig = []
    for item in items:
        if isinstance(item[0], str):
            cconn, cneg, citems, cn = item
            sub = _items_sig(citems, connection)
            if sub is BAD_DETAIL:
                return BAD_DETAIL
            sig.append((cconn, cneg, sub, cn))
        else:
            struct, value = item
            detail = _spec_detail(struct, value, connection)
            if detail is BAD_DETAIL:
                return BAD_DETAIL
            sig.append((struct, detail))
    return tuple(sig)


def _ops_sig(lqs, connection):
    """The value-bearing signature of a lazy chain's recorded ops: every
    input _lazy_build() can observe, so equal sigs produce equal builds.
    BAD_DETAIL when a leaf's rhs can't be fingerprinted (the real build
    then decides; such chains aren't memoized)."""
    parts = [tuple(getattr(lqs.model._meta, "ordering", None) or ())]
    for op in lqs._lazy_ops:
        kind = op[0]
        if kind == "filter" or kind == "exclude":
            isig = _items_sig(op[3], connection)
            if isig is BAD_DETAIL:
                return BAD_DETAIL
            parts.append((kind, isig))
        elif kind == "annotate":
            sig = (
                kind,
                op[2],
                tuple((a, _expr_key(raw), _expr_key(res)) for a, raw, res in op[1]),
            )
            if any(k is BAD_DETAIL or r is BAD_DETAIL for _a, k, r in sig[2]):
                return BAD_DETAIL
            try:
                hash(sig)
            except TypeError:
                return BAD_DETAIL
            parts.append(sig)
        else:
            parts.append(op)
    return tuple(parts)


def _ops_leafs(ops):
    """Leaf specs in _lazy_build()'s collection order (per-op DFS)."""
    return tuple(
        item for op in ops if op[0] == "filter" or op[0] == "exclude" for item in _iter_specs(op[3])
    )


def _spec_flags(spec):
    """A leaf spec's (contains_aggregate, contains_over_clause) - aggref
    specs carry the resolved annotation's flags in the emitted slot; field
    leafs are never aggregate/over (rhs is a direct value)."""
    emitted = spec[0][3]
    if emitted and emitted[0] == _AGGREF_EMIT:
        return emitted[1], emitted[2]
    return False, False


def _items_flags(items):
    """A spec tree's aggregate/over clause flags (any descendant leaf)."""
    agg = over = False
    for item in items:
        if isinstance(item[0], str):
            ca, co = _items_flags(item[2])
        else:
            ca, co = _spec_flags(item)
        agg = agg or ca
        over = over or co
        if agg and over:
            break
    return agg, over


def _specs_split(items, in_negated, connector):
    """WhereNode.split_having_qualify() mirrored over a spec tree: returns
    (where, having, qualify) leaf lists in each clause's param order.
    items are the children of a node whose own in_negated was already
    folded by the caller."""
    has_agg, has_over = _items_flags(items)
    if not has_agg and not has_over:
        return list(_iter_specs(items)), [], []
    must_connected = (
        (in_negated and connector == "AND")
        or (not in_negated and connector == "OR")
        or connector == "XOR"
    )
    if must_connected and has_agg and not has_over:
        # split_having_qualify()'s whole-node-to-HAVING shortcut.
        return [], list(_iter_specs(items)), []
    w, h, q = [], [], []
    for item in items:
        if isinstance(item[0], str):
            cconn, cneg, citems, _n = item
            cw, ch, cq = _specs_split(citems, in_negated ^ cneg, cconn)
            w += cw
            h += ch
            q += cq
        else:
            agg, over = _spec_flags(item)
            (q if over else h if agg else w).append(item)
    if must_connected and q:
        # Disjunctive heterogeneous predicates -> the whole node qualifies.
        return [], [], list(_iter_specs(items))
    return w, h, q


def _ops_leafs_ann(ops):
    """Leaf specs in as_sql() param order for annotate-bearing chains:
    where-part leafs, then having, then qualify - split_having_qualify()
    semantics over the recorded spec trees."""
    w, h, q = [], [], []
    for op in ops:
        if op[0] == "filter":
            ow, oh, oq = _specs_split(op[3], False, "AND")
        elif op[0] == "exclude":
            # exclude() adds ~Q - its items live under a negated AND node
            # whose in_negated is True (root where isn't negated).
            ow, oh, oq = _specs_split(op[3], True, "AND")
        else:
            continue
        w += ow
        h += oh
        q += oq
    return tuple(w + h + q)


def _lazy_built(lqs, connection, db):
    """(shape, leaf_specs, vkind) for the recorded ops, or _NO_SHAPE.

    Memoized on (model, db, ops_sig): the ops_sig carries every input that
    changes the build (leaf structs + value details, op fields, Meta.ordering),
    so a hit skips the join-bookkeeping walk entirely."""
    built = lqs._lazy_built
    if built is not None:
        return built
    osig = _ops_sig(lqs, connection)
    if osig is BAD_DETAIL:
        built = lqs._lazy_built = _lazy_build(lqs, connection)
        return built
    bkey = (lqs.model, db, osig)
    built = _BUILD_MEMO.get(bkey, _MISS)
    if built is _MISS:
        if _BUILD_SEEN.first_sight(bkey):
            # First sight of this chain: don't build its shape (or fill anything): realize it
            # (cache.SeenSet explains why). Not latched, so the next evaluation asks again.
            return _UNSEEN
        built = lqs._lazy_built = _lazy_build(lqs, connection)
        _BUILD_MEMO.put(bkey, built if built is _NO_SHAPE else (built[0], built[2], built[3]))
        return built
    if built is _NO_SHAPE:
        return _NO_SHAPE
    shape, vkind, ann_exprs = built
    leafs = (
        _ops_leafs_ann(lqs._lazy_ops)
        if any(op[0] == "annotate" for op in lqs._lazy_ops)
        else _ops_leafs(lqs._lazy_ops)
    )
    built = (shape, leafs, vkind, ann_exprs)
    lqs._lazy_built = built
    return built
