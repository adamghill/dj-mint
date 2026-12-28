"""filter() arguments and values() names -> specs: which field, joins and lookup each one means."""

import copy
import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import FieldDoesNotExist
from django.db.models import Field, Model, Q
from django.db.models import lookups as django_lookups
from django.db.models.constants import LOOKUP_SEP
from django.db.models.expressions import Col, Expression
from django.db.models.fields import CharField, IntegerField, TextField
from django.db.models.fields import related_lookups as django_related_lookups
from django.db.models.fields.json import JSONField
from django.db.models.fields.related import ForeignKey
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.db.models.lookups import In
from django.db.models.query import QuerySet
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.query import Query

from ..cache import ShapeCache
from ..shape import column_sig, plain_join_field
from .keys import _MISS


def _resolve_chain(model, parts):
    """(emitted, active_n, targets, field) for parts as a field chain, or
    None.

    Mirrors names_to_path() + trim_joins(): emitted is (table, join_field,
    direct, m2m, join_cols) for every join setup_joins() would create -
    forward hops, reverse rels, and M2M's two-hop through path. active_n is
    how many leading hops survive trim_joins() popping trailing DIRECT hops
    whose join columns are already carried by the parent table (`author__id`
    and bare `author` collapse to the author_id col on the base table).
    targets is the leaf's column fields post-trim; field is final_field,
    the col's output_field."""
    opts = model._meta
    path = []
    field = targets = None
    for i, part in enumerate(parts):
        try:
            f = opts.pk if part == "pk" else opts.get_field(part)
        except Exception:  # noqa: BLE001 - unknown name: stock raises the canonical error
            return None
        pathinfos = getattr(f, "path_infos", None)
        if pathinfos is None:
            if i != len(parts) - 1 or not isinstance(f, Field):
                return None
            field = f
            targets = (f,)
        else:
            if any(p.filtered_relation or not plain_join_field(p.join_field) for p in pathinfos):
                return None
            path.extend(pathinfos)
            opts = path[-1].to_opts
            if i == len(parts) - 1:
                field = path[-1].join_field
                targets = path[-1].target_fields
    if field is None or not targets or len(targets) != 1:
        return None  # ColPairs (composite FKs) are outside the whitelist
    emitted = []
    for info in path:
        jf = info.join_field
        try:
            cols = tuple((lhs.column, rhs.column) for lhs, rhs in jf.get_joining_fields())
        except Exception:  # noqa: BLE001 - custom relations can raise anything: stock builds the join
            return None
        emitted.append((info.to_opts.db_table, jf, info.direct, info.m2m, cols))
    # trim_joins() walks the path backwards popping direct hops whose join
    # targets are all among the leaf's own target columns.
    active = len(emitted)
    cur_targets = list(targets)
    while active:
        _table, jf, direct, _m2m, _cols = emitted[active - 1]
        if not direct:
            break
        foreign = getattr(jf, "foreign_related_fields", None)
        related = getattr(jf, "related_fields", None)
        if not foreign or not related:
            break
        join_targets = {t.column for t in foreign}
        cur = {t.column for t in cur_targets}
        if not cur.issubset(join_targets):
            break
        tmap = {r[1].column: r[0] for r in related if r[1].column in cur}
        cur_targets = [tmap[t.column] for t in cur_targets]
        active -= 1
    return emitted, active, cur_targets, field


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
    get_transform = getattr(type(owner), "get_transform", None)
    if isinstance(owner, ForeignObjectRel):
        # Rel objects delegate to the concrete field's mixin registry -
        # pure, and the only way reverse-rel leafs resolve lookups.
        return (
            get_lookup is ForeignObjectRel.get_lookup
            and get_transform is ForeignObjectRel.get_transform
        )
    if get_lookup is not RegisterLookupMixin.get_lookup:
        return False
    if get_transform is RegisterLookupMixin.get_transform:
        return True
    return isinstance(owner, JSONField) and get_transform is JSONField.get_transform


def _accessor_owner(lhs):
    """The object lhs.get_lookup/get_transform delegates to: a Col forwards
    to its output_field, transforms answer on themselves, and a plain
    Expression's accessors delegate to its output_field too (annotation-ref
    leafs). An expr overriding either accessor answers on itself - probing
    it would fire custom behavior _pure_accessors() exists to avoid."""
    if isinstance(lhs, Col):
        return lhs.output_field
    t = type(lhs)
    if (
        getattr(t, "get_lookup", None) is Expression.get_lookup
        and getattr(t, "get_transform", None) is Expression.get_transform
    ):
        try:
            return lhs.output_field or lhs
        except Exception:  # noqa: BLE001 - output_field can raise anything: the expr answers itself
            return lhs
    return lhs


def _resolve_leaf(model, name, value):
    """(lookup_cls, col, transforms, value, emitted, active_n) recipe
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
        if r is not None:
            resolved = r
            break
    if resolved is None:
        return None
    emitted, active_n, targets, field = resolved
    rest = parts[n:]
    # _get_col() builds leaf lhs as target.get_col(alias, final_field) - the
    # explicit output_field matters for relations (RelatedExact's prep reads
    # lhs.output_field.path_infos; output_field must be the FK itself). The
    # col alias here is the hop's free table name; _leaf_clause() rebuilds
    # it if alias bookkeeping resolved a reuse or T%d alias instead.
    alias = emitted[active_n - 1][0] if active_n else model._meta.db_table
    col = targets[0].get_col(alias, field)
    related = field.related_model if field.is_relation else None
    if related is not None:
        # check_related_objects(): model instances must be instances of the
        # field's related model - mismatches are stock's ValueError.
        vals = value if isinstance(value, (list, tuple)) else (value,)
        for v in vals:
            if isinstance(v, Model) and not isinstance(v, related):
                return None
    return _leaf_tail(col, rest, value, tuple(emitted), active_n, related)


def _leaf_tail(lhs_base, rest, value, emitted, active_n, related):
    """The transform/lookup tail of leaf resolution, shared by field leafs
    (_resolve_leaf) and annotation-ref leafs (_resolve_ann_spec): resolve
    the `__tail` into transforms + a lookup class on lhs_base, gate the
    rhs, and produce the spec. lhs_base is what _spec_leaf() rebuilds from
    - a Col for field leafs, the resolved annotation expr for aggrefs."""
    is_aggref = emitted[:1] == (_AGGREF_EMIT,)
    if is_aggref:
        try:
            # The expr lands in _items_sig() - it must hash for memoizing.
            hash(lhs_base.identity)
        except (AttributeError, TypeError):
            return None
    transforms = []
    lhs = lhs_base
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
        except Exception:  # noqa: BLE001 - transforms are user code: stock decides
            return None
        transforms.append(tcls)
    if rest:
        lookup_name = rest[-1]
        if not _pure_accessors(_accessor_owner(lhs)):
            return None
        try:
            lookup_cls = lhs.get_lookup(lookup_name)
        except Exception:  # noqa: BLE001 - get_lookup() is user-extensible: treat as no lookup
            lookup_cls = None
        if not isinstance(lookup_cls, type):
            # Not a lookup - try it as a transform meaning __exact
            # (created__date, created__year).
            tcls = lhs.get_transform(lookup_name)
            if tcls is None:
                return None
            try:
                lhs = tcls(lhs)
            except Exception:  # noqa: BLE001 - transforms are user code: stock decides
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
    elif isinstance(value, (list, tuple)) and any(hasattr(v, "resolve_expression") for v in value):
        # has_keys=[KeyTransform(...)] and friends: same non-param SQL.
        return None
    try:
        output_field = lhs.output_field
    except Exception:  # noqa: BLE001 - see below
        # Unresolvable output_field (CombinedExpression over mismatched
        # types) - stock raises FieldError through its own resolve path.
        return None
    spec_tail = (emitted, active_n, output_field)
    try:
        leaf = lookup_cls(lhs, value)
    except Exception:  # noqa: BLE001 - lookups are user code: stock raises the real error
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
        return ((lookup_cls, lhs_base, tuple(transforms), *spec_tail, related), True)
    if not leaf.rhs_is_direct_value() or (not is_aggref and column_sig(leaf.lhs) is None):
        return None
    return ((lookup_cls, lhs_base, tuple(transforms), *spec_tail, related), value)


# Marks an annotation-ref leaf's struct in the emitted slot alongside its
# split_having_qualify() flags (field leafs store join hops there, and
# ann-chain specs never reach _walk_level's emitted bookkeeping).
def _resolve_ann_spec(ann_exprs, name, value):
    """_resolve_leaf() for `ann_alias__lookup=value` leafs: solve_lookup_type()
    resolves a name prefix against query.annotations BEFORE names_to_path,
    so a filter() on an annotation makes the resolved expr the leaf lhs.
    ann_exprs = {alias: resolved expr} from the chain's annotate ops."""
    parts = name.split("__")
    expr = ann_exprs.get(parts[0])
    if expr is None:
        return None
    emitted = (
        _AGGREF_EMIT,
        expr.contains_aggregate,
        expr.contains_over_clause,
    )
    return _leaf_tail(expr, parts[1:], value, emitted, 0, None)


_AGGREF_EMIT = "aggref"


def _ann_exprs(ops):
    """{alias: resolved expr} the chain's annotate ops record, record order."""
    return {a: res for op in ops if op[0] == "annotate" for a, _raw, res in op[1]}


def _spec_leaf(spec, col=None):
    """The Lookup instance a leaf spec describes - re-instantiated per use
    (process_rhs() is not idempotent). col overrides the spec col's alias
    with the one join bookkeeping resolved (a reuse or T%d alias)."""
    (lookup_cls, c, transforms, _emitted, _active_n, _of, _rel), value = spec
    lhs = col if col is not None else c
    for tcls in transforms:
        lhs = tcls(lhs)
    return lookup_cls(lhs, value)


_UNRESOLVED = "unresolved"

# (model, name, type(value)) -> (struct, mode, related, plain) | _UNRESOLVED.
# The resolved spec structure is value-independent once the value's type is
# fixed; per-value branches (In materialization, the None -> IsNull rewrite,
# related-model/expression item scans) are re-applied on hit.
_LEAF_MEMO = ShapeCache()

# Lookups whose constructor, for a direct value and no transforms, only runs the lhs field's
# get_prep_value() on the rhs (or on each item, for the In family) - Lookup.__init__,
# Lookup.get_prep_lookup(), FieldGetDbPrepValueIterableMixin, IntegerFieldFloatRounding (a no-op
# for int) and RelatedLookupMixin (get_normalized_value() is a no-op for a non-Model, non-tuple
# value; then the target field's get_prep_value()). Exact classes only: a subclass, or a lookup a
# project registers, may do anything.
_PLAIN_LOOKUPS = frozenset(
    cls
    for name in (
        "Exact",
        "IExact",
        "GreaterThan",
        "GreaterThanOrEqual",
        "LessThan",
        "LessThanOrEqual",
        "In",
        "Contains",
        "IContains",
        "StartsWith",
        "IStartsWith",
        "EndsWith",
        "IEndsWith",
        "IntegerFieldExact",
        "IntegerGreaterThan",
        "IntegerGreaterThanOrEqual",
        "IntegerLessThan",
        "IntegerLessThanOrEqual",
        "IntegerFieldIn",
    )
    if isinstance(cls := getattr(django_lookups, name, None), type)
) | frozenset(
    cls
    for name in (
        "RelatedExact",
        "RelatedIn",
        "RelatedGreaterThan",
        "RelatedGreaterThanOrEqual",
        "RelatedLessThan",
        "RelatedLessThanOrEqual",
    )
    if isinstance(cls := getattr(django_related_lookups, name, None), type)
)
# The stock get_prep_value()/to_python() whose result for an exact int (integer fields: int())
# or an exact str (text fields: returned as is) can't raise, warn or call anything else.
_INT_PREP = IntegerField.get_prep_value
_STR_PREP = (
    CharField.get_prep_value,
    CharField.to_python,
    TextField.get_prep_value,
    TextField.to_python,
)
_FIELD_PREP = Field.get_prep_value
_FK_PREP = ForeignKey.get_prep_value


def _plain_value_types(struct):
    """The value types for which building this spec's lookup can't raise, warn or call user
    code - so a memo hit can skip _spec_leaf()'s replay of stock's filter()-time validation.
    Empty when that can't be proven: transforms, a lookup or a field that isn't stock's own."""
    lookup_cls, col, transforms = struct[0], struct[1], struct[2]
    if transforms or lookup_cls not in _PLAIN_LOOKUPS or Field.get_prep_value is not _FIELD_PREP:
        return frozenset()
    field = getattr(col, "output_field", None)
    if not isinstance(field, Field):
        return frozenset()
    if field.is_relation:
        # ForeignKey.get_prep_value() and RelatedLookupMixin both prepare with the target field.
        if type(field).get_prep_value is not _FK_PREP:
            return frozenset()
        infos = field.path_infos
        if len(infos) != 1 or len(infos[-1].target_fields) != 1:
            return frozenset()
        field = infos[-1].target_fields[-1]
        if field.is_relation:
            return frozenset()
    cls = type(field)
    if cls.get_prep_value is _INT_PREP:
        return frozenset((int,))
    if (cls.get_prep_value, cls.to_python) in (_STR_PREP[:2], _STR_PREP[2:]):
        return frozenset((str,))
    return frozenset()


def _resolve_spec(model, name, value):
    """Memoized _resolve_leaf(): returns (struct, value) or None."""
    key = (model, name, type(value))
    ent = _LEAF_MEMO.get(key, _MISS)
    if ent is _MISS:
        spec = _resolve_leaf(model, name, value)
        if spec is None:
            _LEAF_MEMO.put(key, _UNRESOLVED)
            return None
        struct, spec_value = spec
        # spec_value differs from value for In materialization (an iterable
        # consumed into a list) and the None -> IsNull rewrite (True).
        mode = 0 if spec_value is value else (2 if spec_value is True else 1)
        _LEAF_MEMO.put(key, (struct, mode, struct[6], _plain_value_types(struct)))
        return spec
    if ent is _UNRESOLVED:
        return None
    struct, mode, related, plain = ent
    if mode == 2:
        return (struct, True)
    if mode == 1:
        try:
            value = list(value)
        except TypeError:
            return None
    if isinstance(value, (list, tuple)):
        if not (plain and set(map(type, value)) <= plain):
            # (Items all of a plain type - exact int/str - pass every check here: no loop.)
            for v in value:
                if hasattr(v, "resolve_expression"):
                    return None
                if related is not None and isinstance(v, Model) and not isinstance(v, related):
                    return None
                if type(v) not in plain:
                    plain = ()
        if not plain or not issubclass(struct[0], In):
            # A list rhs is only plain for the In family (Exact with a list prepares it whole).
            _spec_leaf((struct, value))
        return (struct, value)
    if related is not None and isinstance(value, Model) and not isinstance(value, related):
        return None
    # Replay the lookup's __init__ validation (get_prep_lookup()): stock runs
    # it inside .filter() - unsaved related instances, uncoercible values and
    # friends must raise there, not defer to evaluation. Skipped only where it
    # provably can't raise, warn or call anything (_plain_value_types()).
    if type(value) not in plain:
        _spec_leaf((struct, value))
    return (struct, value)


# Element types a shallow copy freezes completely: immutable scalars (subclasses included, e.g.
# TextChoices members). Anything else - model instances, nested containers - can change after
# filter() in ways a copy of the outer container would not capture.
_SNAPSHOT_ELEMENTS = (
    str,
    int,
    float,
    Decimal,
    UUID,
    bytes,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    type(None),
)
_CONTAINERS = (list, tuple, set, frozenset, dict)
_NOT_EXACT: Any = object()


def _snapshot(spec, value):
    """The value stock captured inside filter(), for a spec whose rhs is the caller's own
    container - or _NOT_EXACT when a copy can't reproduce it (fall back to stock).

    Lookup.__init__ runs get_prep_lookup(): In/Range build a new list of prepared values and
    RelatedIn normalizes instances to key values, so stock never sees the caller mutate the
    container afterwards. A lookup that keeps the caller's object (JSONField serializes it at
    compile time) does see later mutations, and so must the recorded spec."""
    struct, spec_value = spec
    if spec_value is not value or not isinstance(value, _CONTAINERS):
        return spec
    # Stock's In family always prepares a new list from a direct-value rhs
    # (FieldGetDbPrepValueIterableMixin, RelatedIn): no need to build the lookup to find out.
    if not (struct[0] in _PLAIN_LOOKUPS and issubclass(struct[0], In) and not struct[2]) and (
        _spec_leaf(spec).rhs is value
    ):
        return spec
    items = value.values() if isinstance(value, dict) else value
    if not all(isinstance(v, _SNAPSHOT_ELEMENTS) for v in items):
        return _NOT_EXACT
    if type(value) in (tuple, frozenset):
        return spec
    return (struct, copy.copy(value))


def _resolve_specs(model, kwargs, ann=None):
    """(specs, kwargs) - [(struct, value), ...] in Q's sorted-kwargs
    order, plus kwargs with any single-use iterables materialized for the
    replay path - or None to fall back to stock. ann = the chain's
    {alias: resolved expr} - solve_lookup_type() checks annotations before
    names_to_path, so an alias colliding with a field resolves to the
    annotation."""
    specs = []
    norm = None
    for name, value in sorted(kwargs.items()):
        spec = _resolve_ann_spec(ann, name, value) if ann else None
        if spec is None:
            spec = _resolve_spec(model, name, value)
        if spec is None:
            return None
        snap = _snapshot(spec, value)
        if snap is _NOT_EXACT:
            return None
        specs.append(snap)
        if (snap is not spec) or (spec[1] is not value and issubclass(spec[0][0], In)):
            # Replay needs what stock captured at filter() time: the snapshot of a container
            # the caller may mutate later, or the materialized list of a consumed iterator.
            # Other transforms (None -> IsNull(col, True)) are leaf-internal; stock redoes
            # them on replay.
            norm = norm or dict(kwargs)
            norm[name] = snap[1]
    return specs, (norm if norm is not None else dict(kwargs))


def _resolve_q(model, q, ann=None):
    """(connector, negated, items, n_children) spec tree for a Q object, or
    None. items hold leaf specs or nested trees; n_children is the real
    len(q.children) (empty subtrees count for JoinPromoter voting).

    Children splice per WhereNode.add()'s squash rule: a non-negated child
    node whose connector matches the parent's - or which holds a single
    child - merges its children into the parent."""
    items = []
    for child in q.children:
        if isinstance(child, Q):
            sub = _resolve_q(model, child, ann)
            if sub is None:
                return None
            cconn, cneg, citems, _ = sub
            if citems:
                if not cneg and (cconn == q.connector or len(citems) == 1):
                    items.extend(citems)
                else:
                    items.append(sub)
        elif isinstance(child, tuple) and len(child) == 2:
            spec = _resolve_ann_spec(ann, child[0], child[1]) if ann else None
            if spec is None:
                spec = _resolve_spec(model, child[0], child[1])
            # spec[1] is not child[1] means the rhs was materialized (an
            # iterator consumed for __in) - replaying the original Q would
            # then see an exhausted generator: let stock resolve it.
            if spec is None or spec[1] is not child[1]:
                return None
            if _snapshot(spec, child[1]) is not spec:
                # Stock snapshots this container inside filter(); a replay of the caller's Q
                # would read it later. Let stock resolve it.
                return None
            items.append(spec)
        else:
            return None
    return (q.connector, q.negated, tuple(items), len(q.children))


_VFIELD_MEMO = ShapeCache()


def _resolve_values_fields(model, fields):
    """The fields tuple as values()/values_list() would store it, or None
    when a name needs machinery outside the lazy whitelist - lookups,
    annotations, expressions and M2M all resolve through Query.set_values()
    internals we don't reproduce."""
    ok = _VFIELD_MEMO.get((model, fields), _MISS)
    if ok is _MISS:
        ok = True
        for name in fields:
            if not isinstance(name, str) or LOOKUP_SEP in name:
                ok = False
                break
            if name == "pk":
                continue
            try:
                field = model._meta.get_field(name)
            except FieldDoesNotExist:
                ok = False
                break
            if not getattr(field, "concrete", False) or getattr(field, "many_to_many", False):
                ok = False
                break
        _VFIELD_MEMO.put((model, fields), ok)
    return fields if ok else None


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
