"""Deferred queryset construction (djox-style op notes).

Whitelisted queryset methods - filter()/exclude() with direct-value kwargs,
order_by() with strings, reverse(), and [a:b] slices - don't build a Query.
They record an op on a LazyQuerySet, a real QuerySet subclass whose .query
property replays the ops onto a real queryset on first touch, so any
non-whitelisted method (annotate, values, prefetch, ...) gets exact stock
semantics transparently.

The whitelisted evals (_fetch_all/list(), iterator(), count(), exists())
translate the ops into query_shape()'s format and share SHAPE_CACHE with
the compiled path: on a hit no Query is materialized at all. Where params
come from re-instantiated lookup objects (field.get_col() + get_lookup())
driven through the same process_rhs() calls as_sql() makes.

Safety: per lazy shape, the first eval replays the ops onto a real queryset,
verifies lazy_shape == query_shape(realized.query) AND that lazily-derived
params same_values() the real compiled params; either mismatch marks the
lazy key LEFT_TO_DJANGO and every later eval materializes. SQL always comes
from Django's own as_sql() on the miss.
"""

import copy
import datetime
import threading
import warnings
from decimal import Decimal
from itertools import chain
from operator import attrgetter
from typing import Any, Generic
from uuid import UUID

import django
from django.conf import settings
from django.core.exceptions import EmptyResultSet, FieldDoesNotExist
from django.db import connections
from django.db.models import Field, FilteredRelation, Model, Prefetch, Q
from django.db.models import lookups as django_lookups
from django.db.models.constants import LOOKUP_SEP
from django.db.models.expressions import (
    Col,
    Expression,
    OuterRef,
    ResolvedOuterRef,
    Subquery,
    Value,
)
from django.db.models.fields import CharField, IntegerField, TextField
from django.db.models.fields import related_lookups as django_related_lookups
from django.db.models.fields.json import JSONField
from django.db.models.fields.related import ForeignKey
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.db.models.lookups import In, IsNull, YearLookup
from django.db.models.query import (
    GET_ITERATOR_CHUNK_SIZE,
    MAX_GET_RESULTS,
    REPR_OUTPUT_SIZE,
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils import timezone

from ._djmint import convert_iter, fetch_convert, fetch_hydrate, hydrate_iter
from .cache import LEFT_TO_DJANGO, MAX_SHAPES, SHAPE_CACHE, SeenSet, ShapeCache
from .eligibility import fetch_mode
from .execute import (
    CompileCache,
    compile_fingerprint,
    detach_compiler,
    execute_rows,
)
from .iterables import (
    DEFAULT_FETCH_MODE,
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
    ValuesKind,
    finish_rows,
    finished_rows,
    model_plan,
    values_plan,
)
from .mode import MODE
from .shape import (
    BAD_DETAIL,
    column_sig,
    leaf_sig,
    lookup_detail,
    plain_compile,
    plain_join_field,
    query_shape,
    same_values,
    select_exprs,
    shape_matches_nothing,
    sr_sig,
)
from .single import (
    QS_CAPTURE,
    STOCK_COUNT,
    STOCK_EXISTS,
    UNEXTRACTABLE,
    fetch_one,
    prefix_params,
    single_key,
    stock_execute,
)

_SET_DICT = object.__setattr__
_STOCK_FILTER = QuerySet.filter
_STOCK_EXCLUDE = QuerySet.exclude
_STOCK_ORDER_BY = QuerySet.order_by
_STOCK_SELECT_RELATED = QuerySet.select_related
_STOCK_VALUES = QuerySet.values
_STOCK_VALUES_LIST = QuerySet.values_list
_STOCK_REVERSE = QuerySet.reverse
_STOCK_DISTINCT = QuerySet.distinct
_STOCK_ONLY = QuerySet.only
_STOCK_PREFETCH = QuerySet.prefetch_related
_STOCK_DEFER = QuerySet.defer
_STOCK_GETITEM = QuerySet.__getitem__
_STOCK_ANNOTATE = QuerySet.annotate
_STOCK_ALIAS = QuerySet.alias
_STOCK_GET = QuerySet.get
_FIRST_LAST_HONORS_NO_ORDERING = django.VERSION >= (6, 1)
_STOCK_FIRST = QuerySet.first
_STOCK_LAST = QuerySet.last


_REALIZE = object()
_NO_SHAPE = object()
# _lazy_built()/_lazy_entry(): the chain's first sight (cache.SeenSet). Realize it, and run it
# on the plain path: the second sight builds and fills, so nothing reads a shape walked now.
_UNSEEN = object()
_VALUES_KINDS = {
    ValuesIterable: (MintValuesIterable, ValuesKind.DICT),
    ValuesListIterable: (MintValuesListIterable, ValuesKind.TUPLE),
    FlatValuesListIterable: (MintFlatValuesListIterable, ValuesKind.FLAT),
}


# Lazy shapes proven divergent from the real query's shape (or whose lazy
# params didn't match): never retried. Separate from SHAPE_CACHE so lazy
# bookkeeping can't masquerade as cached SQL and the cache stays shareable.
class _BoundedSet(set):
    """A set that forgets everything when it fills up. For _LAZY_LEFT that is safe: a forgotten
    divergent shape is simply re-verified (and re-marked) on its next evaluation."""

    def add(self, item):
        if len(self) >= MAX_SHAPES:
            self.clear()
        super().add(item)


_LAZY_LEFT = _BoundedSet()


def _forget_lazy_shapes(**_details):
    _LAZY_LEFT.clear()
    _PARAM_COMPILERS.clear()
    _LEAF_MEMO.clear()
    _BUILD_MEMO.clear()
    _BUILD_SEEN.clear()
    _ANN_SINGLE.clear()
    _ANN_PARAMS_MEMO.clear()
    _PARAMS_MEMO.clear()
    _DETAIL_MEMO.clear()
    _PREFIX_MEMO.clear()
    _VFIELD_MEMO.clear()
    _ANN_CHECK.clear()


from django.core.signals import setting_changed  # noqa: E402

setting_changed.connect(_forget_lazy_shapes)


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


_MISS: Any = object()  # sentinel; Any so narrowing on assignment does not pin `ent` to `object`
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


# _lazy_class_for()'s checks as one C-level attrgetter + tuple compare: the pristine values a
# fresh QuerySet/Query carries. `==` against these is as strict as the truthiness tests it
# replaces or stricter ({} for select_related, [] for select): a stricter miss only means stock.
_QS_STATE = attrgetter(
    "_iterable_class",
    "_fields",
    "_result_cache",
    "_sticky_filter",
    "_defer_next_filter",
    "_prefetch_related_lookups",
)
_QS_PRISTINE = (ModelIterable, None, None, False, False, ())
_QUERY_STATE = attrgetter(
    "default_cols",
    "select",
    "group_by",
    "order_by",
    "low_mark",
    "high_mark",
    "distinct",
    "distinct_fields",
    "select_for_update",
    "select_related",
    "values_select",
    "selected",
    "annotations",
    "annotation_select_mask",
    "combinator",
    "extra",
    "extra_tables",
    "extra_order_by",
    "deferred_loading",
    "explain_info",
    "default_ordering",
    "standard_ordering",
    "_filtered_relations",
)
_QUERY_PRISTINE = (
    True,
    (),
    None,
    (),
    0,
    None,
    False,
    (),
    False,
    False,
    (),
    None,
    {},
    None,
    None,
    {},
    (),
    (),
    (frozenset(), True),
    None,
    True,
    True,
    {},
)


def _lazy_class_for(qs):
    """The LazyQuerySet class that can record on the plain queryset `qs`, or None for stock.

    The lazy cache key encodes only model + recorded ops - state already on
    qs (a where clause, annotations, values(), prefetch, a combinator,
    slicing, ...) is invisible to it and would collide with a pristine base
    producing different SQL. Anything but the QuerySet/Query defaults goes
    stock."""
    if _QS_STATE(qs) != _QS_PRISTINE or not getattr(qs, "_cloning_enabled", True):
        return None
    q = qs.query
    where = q.where
    if not (
        type(q) is Query  # a project's own can filter or compile differently
        and type(where) is WhereNode
        and not where.children
        and not where.negated
        and _QUERY_STATE(q) == _QUERY_PRISTINE
    ):
        return None
    cls = type(qs)
    return LazyQuerySet if cls is QuerySet else _custom_lazy_class(cls)


# What a QuerySet subclass may define and still be recorded, besides names QuerySet doesn't have.
# The lazy layer takes shortcuts past the other methods (get() doesn't call filter(), a recorded
# op doesn't call _clone()), so a class that overrides one of those runs stock. It never takes a
# shortcut past these: it calls _fetch_all() where stock does, and leaves writes to the caller.
_OVERRIDABLE = frozenset(
    {
        "_fetch_all",
        "as_manager",
        *(
            prefix + name
            for prefix in ("", "a")
            for name in (
                "bulk_create",
                "bulk_update",
                "create",
                "delete",
                "get_or_create",
                "update",
                "update_or_create",
            )
        ),
    }
)
# What Python itself puts in a class's __dict__, and typing's subscript hook.
_CLASS_METADATA = frozenset(
    {
        "__annotate__",
        "__annotate_func__",
        "__annotations__",
        "__annotations_cache__",
        "__class_getitem__",
        "__dict__",
        "__doc__",
        "__firstlineno__",
        "__module__",
        "__orig_bases__",
        "__parameters__",
        "__qualname__",
        "__static_attributes__",
        "__type_params__",
        "__weakref__",
    }
)
_CUSTOM_LAZY = "_dj_mint_lazy_class"  # (class or None, class dicts looked at, their total length)


def _custom_lazy_class(cls):
    """The LazyQuerySet subclass for a project's own QuerySet class, or None if it needs stock.

    Kept in the class's own __dict__, so it's freed with the class. The dicts' total length is
    checked on every use: a method patched onto the class later (mock.patch.object) adds a name."""
    cached = cls.__dict__.get(_CUSTOM_LAZY)
    if cached is not None and sum(map(len, cached[1])) == cached[2]:
        return cached[0]
    custom = [c for c in cls.__mro__ if c not in QuerySet.__mro__ and c is not Generic]
    lazy_class = None
    if type(cls) is type and all(_recordable(name) for c in custom for name in c.__dict__):
        # (cls, LazyQuerySet): the project's methods run first and super() reaches the lazy layer,
        # exactly where it reaches QuerySet in stock.
        lazy_class = type(
            cls.__name__,
            (cls, LazyQuerySet),
            {
                "__module__": cls.__module__,
                "__qualname__": cls.__qualname__,
                "__doc__": cls.__doc__,
                "_lazy_stock_class": cls,
                # `self.__class__(...)` in a project's method builds its own class, as in stock.
                "__class__": property(lambda self: cls),
            },
        )
    dicts = tuple(c.__dict__ for c in custom)
    setattr(cls, _CUSTOM_LAZY, None)  # counted below
    setattr(cls, _CUSTOM_LAZY, (lazy_class, dicts, sum(map(len, dicts))))
    return lazy_class


def _recordable(name):
    if name in _OVERRIDABLE or name in _CLASS_METADATA:
        return True
    if name.startswith("__") and name.endswith("__"):
        return False
    return not (hasattr(LazyQuerySet, name) or name in _LAZY_STATE or name.startswith("_lazy_"))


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

# expr -> compiled select-clause params, for the ann_exprs side of
# _lazy_params(). Keyed on the expr objects held alive by _BUILD_MEMO's
# entries (hash is Expression.identity - structural, so equal exprs share).
_ANN_PARAMS_MEMO = ShapeCache()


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


_PARAMS_EMPTY = "params:emptyresultset"

# (struct, db, value_key) -> params tuple | _PARAMS_EMPTY. Params derive
# deterministically from (lookup, field, value, connection) for whitelisted
# rhs_is_direct_value() leafs; value_key is a content snapshot (the related columns for
# model instances, an itemwise tuple for sequences) so mutating a value can never
# serve stale params.
_PARAMS_MEMO = ShapeCache()


# Types whose equality implies identical db params (`==` and hash are exact).
_EQ_EXACT = frozenset({str, int, bool, bytes, type(None)})
# Types where `==`/hash conflate values that prepare differently (1.0 == Decimal("1.0") ==
# Decimal("1") would share one memo slot, as would 0.0 and -0.0), so key on repr() instead.
_REPR_EXACT = frozenset(
    {float, Decimal, UUID, datetime.date, datetime.datetime, datetime.time, datetime.timedelta}
)


def _param_vkey(value, lhs=None):
    """Exact content key for a spec value: (type, representation) so values that merely
    compare equal (1 / 1.0 / True / Decimal("1.0")) never share params. Raises TypeError for
    values it can't key exactly; the memo lookup treats that as "don't memoize".

    A model instance's params are the columns its relation points at, which `to_field` makes
    something other than the pk: only `lhs`, the leaf's column, says which. Without it (an
    instance inside an expression) an instance can't be keyed."""
    cls = type(value)
    if cls in _EQ_EXACT:
        return (cls, value)
    if cls in _REPR_EXACT:
        return (cls, repr(value))
    if isinstance(value, Model):
        if lhs is None:
            raise TypeError(f"cannot key {cls.__name__} without its lookup's column")
        try:
            columns = django_related_lookups.get_normalized_value(value, lhs)
        except (AttributeError, ValueError):  # not a relation, or unsaved: stock decides
            raise TypeError(f"cannot key {cls.__name__} exactly") from None
        return (cls, tuple([_param_vkey(v) for v in columns]))
    if cls in (list, tuple):
        if len(value) > 1:
            types = set(map(type, value))
            if len(types) == 1 and next(iter(types)) in _EQ_EXACT:
                # One exact type throughout (an `in` list of ints or strs): the items themselves
                # are an exact key, built at C speed. A 3-tuple, so it can't meet the itemwise form.
                return (cls, next(iter(types)), tuple(value))
        return (cls, tuple(_param_vkey(v, lhs) for v in value))
    raise TypeError(f"cannot key {cls.__name__} exactly")


_CTOR_IDENTITY = Expression.__dict__["identity"]


def _exact_expr_key(obj):
    """Exact structural key for an expression (or a piece of its `identity`).

    `Expression.__eq__`/`__hash__` go through `identity`, a tuple of constructor args, so
    `Value(1) == Value(1.0) == Value(True)` (and `Value(Decimal("1")) == Value(Decimal("1.0"))`):
    keying a memo on the expression object itself serves one literal's params for another's.
    Walk the identity and key every literal exactly instead. Raises TypeError for anything it
    can't key exactly (the memo then just skips)."""
    cls = type(obj)
    # The walk is the cost, and most nodes are the strings/ints/tuples of an identity: test
    # those first, before the isinstance/hasattr probes meant for expression objects.
    if cls in _EQ_EXACT:
        return (cls, obj)
    if cls is tuple or cls is list:
        return (cls, tuple([_exact_expr_key(o) for o in obj]))
    if isinstance(obj, type | Field):  # classes, and model fields (hashed by field identity)
        return obj
    # The class, not the instance: hasattr() on the instance would compute the `identity`
    # cached_property (an inspect.signature bind) just to answer the question.
    if hasattr(cls, "identity"):  # expressions, Q, When, ... - Django's constructor-args tuple
        # One expression is keyed several times per evaluation (ops signature, annotation
        # check, params memo), and the walk is the cost. Cache it on the object, stamped with
        # the object's id: copy.copy() (resolve_expression() makes copies and then edits them)
        # duplicates __dict__ but not the id, so a copy never inherits its source's key. Django
        # caches `identity` itself on the instance the same way.
        state = getattr(obj, "__dict__", None)
        cached = state.get("_dj_mint_key") if state is not None else None
        if cached is not None and cached[0] == id(obj):
            return cached[1]
        ctor = state.get("_constructor_args") if state is not None else None
        if cls.identity is _CTOR_IDENTITY and type(ctor) is tuple and len(ctor) == 2:
            # @deconstructible's record of the constructor call. Expression.identity is built
            # from exactly these args, plus the signature's defaults bound through inspect (~6us
            # per new expression): keying the args directly is at least as fine (Sum("x") and
            # Sum("x", distinct=False) merely get two memo slots) and several times cheaper.
            # Only for that identity: Lookup's is its live lhs/rhs, which prep and
            # process_rhs() change after construction.
            args, kwargs = ctor
            key = (
                cls,
                _exact_expr_key(tuple(args)),
                tuple([(k, _exact_expr_key(v)) for k, v in sorted(kwargs.items())]),
            )
        else:
            key = (cls, _exact_expr_key(obj.identity))
        if state is not None:
            state["_dj_mint_key"] = (id(obj), key)
        return key
    if isinstance(obj, tuple | list):  # namedtuple-ish subclasses
        return (cls, tuple([_exact_expr_key(o) for o in obj]))
    if hasattr(obj, "deconstruct") and not isinstance(obj, Model):
        path, args, kwargs = obj.deconstruct()  # F("x"), OrderBy-free leaf helpers
        return (path, _exact_expr_key(tuple(args)), _exact_expr_key(tuple(sorted(kwargs.items()))))
    return _param_vkey(obj)


# Lookup modules whose lookups, on a bare column with no transforms, never read the current
# timezone (only transforms - Extract/Trunc - and YearLookup's bounds do; YearLookup always sits
# on an Extract transform, and is excluded by name besides).
_TZ_FREE_MODULES = frozenset(
    ("django.db.models.lookups", "django.db.models.fields.related_lookups")
)


def _tz_free(struct):
    """Whether a leaf's params can't depend on the current timezone: a plain column, no
    transforms, one of Django's own lookups (not YearLookup)."""
    lookup_cls = struct[0]
    return (
        not struct[2]
        and type(struct[1]) is Col
        and lookup_cls.__module__ in _TZ_FREE_MODULES
        and not issubclass(lookup_cls, YearLookup)
    )


def _lazy_params(leaf_specs, compiler, connection, db, ann_exprs=()):
    """extract_params() over freshly re-instantiated leaf objects - a leaf
    must not be re-processed (process_rhs() can mutate rhs, e.g. UUID
    lookups wrap it in another Replace() every call). params for
    (spec, db, value) triples are memoized so repeat evals skip the compile
    entirely; `compiler` (shared, possibly bound to another thread's
    connection) is copied only when something has to be compiled. ann_exprs
    are the resolved annotation_select exprs in emission order - as_sql()
    emits their select-clause params before the where tree's."""
    work = None
    # Extract/Trunc transforms emit the *current* timezone's name as a
    # param (datetime_extract_sql/_convert_tznames_to_sql); params computed
    # under one timezone would otherwise be served under another. Asked for only
    # when a leaf (or any annotation) could depend on it.
    tzname: Any = _MISS
    params: list = []
    ent: Any
    for expr in ann_exprs:
        if tzname is _MISS:
            tzname = timezone.get_current_timezone_name() if settings.USE_TZ else None
        # ann_exprs are the memoized built entry's own expr objects - their
        # params are a pure function of (expr, db, tz), so compile once.
        try:
            akey = (_exact_expr_key(expr), db, tzname)
            ent = _ANN_PARAMS_MEMO.get(akey, _MISS)
        except TypeError:
            akey = None
            ent = _MISS
        if ent is _MISS:
            if work is None:
                work = copy.copy(compiler)
                work.connection = connection
            _, ps = work.compile(expr)
            ent = tuple(ps)
            if akey is not None:
                _ANN_PARAMS_MEMO.put(akey, ent)
        params.extend(ent)
    for spec in leaf_specs:
        struct, value = spec
        if _tz_free(struct):
            tz = None
        else:
            if tzname is _MISS:
                tzname = timezone.get_current_timezone_name() if settings.USE_TZ else None
            tz = tzname
        try:
            vkey = (struct, db, tz, _param_vkey(value, struct[1]))
            ent = _PARAMS_MEMO.get(vkey, _MISS)
        except TypeError:
            vkey = None
            ent = _MISS
        if ent is _MISS:
            if work is None:
                work = copy.copy(compiler)
                work.connection = connection
            leaf = _spec_leaf(spec)
            try:
                _, ent = work.compile(leaf)
            except EmptyResultSet:
                ent = _PARAMS_EMPTY
            else:
                ent = tuple(ent)
            if vkey is not None:
                _PARAMS_MEMO.put(vkey, ent)
        if ent is _PARAMS_EMPTY:
            raise EmptyResultSet
        params.extend(ent)
    return params


def _lazy_fill(lqs, key, lazy_shape, leafs, connection, ann_exprs=()):
    """_fill() with the caller's already-resolved database pinned on the scratch queryset.

    `qs.db` is a router call, and routers can see (and count) every call: the caller resolved
    it once for this evaluation, so the verifying queryset must not ask again. The pin is
    removed afterwards - the realized queryset is latched onto `lqs`, and later evaluations
    must consult the router themselves, as stock does."""
    qs = lqs._realize()
    pinned = qs._db is None
    if pinned:
        qs._db = connection.alias
    try:
        return _fill(lqs, key, lazy_shape, leafs, connection, ann_exprs)
    finally:
        if pinned:
            qs._db = None


def _fill(lqs, key, lazy_shape, leafs, connection, ann_exprs=()):
    """Shape-miss path: replay the ops onto a real queryset, verify the lazy
    key reproduces query_shape() and lazy params reproduce as_sql()'s
    params, then store Django's own (sql, spec, plan, compiler)."""
    qs = lqs._realize()
    real_shape = query_shape(qs.query, connection)
    if real_shape is None or real_shape != lazy_shape:
        _LAZY_LEFT.add(key)
        return None
    if qs._iterable_class is ModelIterable:
        planned = model_plan(MintModelIterable(qs))
        vkeys = None
    else:
        kind = _VALUES_KINDS.get(qs._iterable_class)
        if kind is None:
            return None
        it_cls, vkind = kind
        planned = values_plan(it_cls(qs), vkind)
        vkeys = (vkind,)
    if isinstance(planned, str):
        return None
    if planned is None:
        # Provably-empty shapes can cache the empty answer; value-dependent
        # empties (in=[]) cannot.
        if shape_matches_nothing(lazy_shape):
            SHAPE_CACHE.put(key, (None, None, None, None))
        return None
    if vkeys is None:
        spec, plan, compiler, compiled = planned
    else:
        keys, plan, compiler, compiled = planned
        spec = ("values", vkeys[0], keys)
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        params = UNEXTRACTABLE
    if params is UNEXTRACTABLE or not same_values(list(compiled[1]), params):
        _LAZY_LEFT.add(key)
        return None
    # Global entries get a detached compiler (no Query values); this call keeps the real one.
    # model_plan()/values_plan() compiled through shaped_compile(), which has usually just
    # stored this very compiler, detached, under the plain shape key: share that copy instead of
    # detaching again (entries are read-only; every user copies before binding a connection).
    real_key = (qs.model, key[1], real_shape)
    stored = SHAPE_CACHE.get(real_key)
    if type(stored) is tuple and stored[1] is not None and stored[1] == compiled[0]:
        detached = stored[0]
    else:
        detached = detach_compiler(compiler)
    entry = (compiled[0], spec, plan, detached)
    SHAPE_CACHE.put(key, entry)
    # _realize() latches onto the lqs, so later evals route through the
    # realized qs - shaped_compile() under the plain shape key for rows,
    # cached_compile()'s per-Query fingerprint for iterator(). Seed both
    # with the same compiler/sql rather than pay a second as_sql().
    SHAPE_CACHE.put_if_absent(real_key, (detached, compiled[0]))
    # Compiling mutates the query: select_related joins materialize into
    # alias_map during as_sql(). The latched _realized queryset therefore
    # reports a different shape on later evals - seed that key too.
    post_shape = query_shape(qs.query, connection)
    if post_shape is not None and post_shape != real_shape:
        SHAPE_CACHE.put_if_absent((qs.model, key[1], post_shape), (detached, compiled[0]))
    # `detached`, not `compiler`: the latter would make a Query <-> compiler reference cycle.
    qs.query._dj_mint_compile = CompileCache(
        (key[1], compile_fingerprint(qs.query), detached, compiled)
    )
    return entry


def _lazy_entry(lqs, db):
    """(shape, leaf_specs, entry, connection) from the lazy cache, or _REALIZE
    to materialize. entry = (sql, spec, plan, compiler); sql is None when the
    shape can provably match nothing. `db` is resolved once by the caller -
    qs.db is a property that calls the router."""
    if (
        lqs._fetch_mode is not DEFAULT_FETCH_MODE
        and _tracks_peers(lqs)
        and any(op[0] in ("select_related", "sr_clear") for op in lqs._lazy_ops)
    ):
        # FETCH_PEERS keeps one peer list per select_related() relation: stock does that
        # (eligibility.ineligible_reason). Decide before building a shape the read can't use.
        return _REALIZE
    connection = connections[db]
    built = _lazy_built(lqs, connection, db)
    if built is _NO_SHAPE:
        return _REALIZE
    if built is _UNSEEN:
        return _UNSEEN
    shape, leafs, vkind, ann_exprs = built
    # _fetch_mode is qs-level state (not on the Query) that changes what the
    # cached spec hydrates (state.fetch_mode/peers tracking) - key on it.
    # vkind distinguishes values()/values_list()/flat, which share a shape.
    key = (lqs.model, db, "lazy", fetch_mode(lqs), vkind, shape)
    if key in _LAZY_LEFT:
        return _REALIZE
    entry = SHAPE_CACHE.get(key)
    if entry is None:
        entry = _lazy_fill(lqs, key, shape, leafs, connection, ann_exprs)
        if entry is None:
            return _REALIZE
    return shape, leafs, ann_exprs, entry, connection


def _tracks_peers(lqs):
    """A model read under FETCH_PEERS (values() ignores the mode). Identity with the default
    mode first, so the usual queryset makes no call."""
    mode = lqs._fetch_mode
    return (
        mode is not None
        and mode is not DEFAULT_FETCH_MODE
        and lqs._fields is None
        and getattr(mode, "track_peers", False)
    )


def _lazy_rows(lqs, db):
    """list(qs) via the lazy path, or _REALIZE / _UNSEEN. `db` is resolved once by the caller."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE or resolved is _UNSEEN:
        return resolved
    _shape, leafs, ann_exprs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return []
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        return []
    rows = execute_rows(
        connection,
        (sql, tuple(params)),
        False,
        GET_ITERATOR_CHUNK_SIZE,
        compiler.col_count if compiler.has_extra_select else None,
    )
    if isinstance(spec, tuple) and spec[0] == "values":
        return fetch_convert(spec[1], spec[2], plan.native, plan.helpers, rows)
    objs = fetch_hydrate(spec, plan.native, plan.helpers, rows)
    if lqs._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(lqs):
        finish_rows(objs, [], None)
    return objs


def _lazy_iter(lqs, db, chunk_size):
    """A generator for qs.iterator(), or None to materialize."""
    resolved = _lazy_entry(lqs, db)
    if resolved is _REALIZE or resolved is _UNSEEN:
        return None
    _shape, leafs, ann_exprs, entry, connection = resolved
    sql, spec, plan, compiler = entry
    if sql is None:
        return iter(())
    try:
        params = _lazy_params(leafs, compiler, connection, connection.alias, ann_exprs)
    except EmptyResultSet:
        return iter(())
    compiled = (sql, tuple(params))
    col_count = compiler.col_count if compiler.has_extra_select else None
    peers = [] if lqs._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(lqs) else None

    def gen():
        if connection.features.can_use_chunked_reads:
            # Same as MintModelIterable's chunked branch: hydrate_iter owns
            # the fetchmany loop; the finally closes on abandonment because
            # RowIter.drop() can't touch Python during teardown.
            if isinstance(spec, tuple) and spec[0] == "values":
                it = convert_iter(
                    execute_rows(connection, compiled, True, chunk_size, col_count),
                    spec[1],
                    spec[2],
                    plan.native,
                    plan.helpers,
                )
            else:
                it = hydrate_iter(
                    execute_rows(connection, compiled, True, chunk_size, col_count),
                    spec,
                    plan.native,
                    plan.helpers,
                )
            try:
                yield from it if peers is None else finished_rows(it, peers, None)
            finally:
                it.close()
        # No chunked reads: stock still asks for the chunked cursor (a server-side cursor on
        # Postgres) and then fetches everything - so does execute_native(chunked=True).
        elif isinstance(spec, tuple) and spec[0] == "values":
            yield from fetch_convert(
                spec[1],
                spec[2],
                plan.native,
                plan.helpers,
                execute_rows(connection, compiled, True, chunk_size, col_count),
            )
        else:
            objs = fetch_hydrate(
                spec,
                plan.native,
                plan.helpers,
                execute_rows(connection, compiled, True, chunk_size, col_count),
            )
            yield from objs if peers is None else finished_rows(objs, peers, None)

    return gen()


# Bare per-(model, db) compilers for process_rhs() on lazily-built leaves
# when no compiled plan exists yet (count/exists hits). _lazy_params() copies
# it before compiling anything; the cached instance itself stays unbound.
_PARAM_COMPILERS = {}

# (db, exact expr keys) -> the literal-prefix params exists() prepends
# (Value(1) -> (1,)); count()'s empty prefix must not collide with it.
_PREFIX_MEMO = ShapeCache(kind="memos")


def _param_compiler(model, db):
    compiler = _PARAM_COMPILERS.get((model, db))
    if compiler is None:
        compiler = _PARAM_COMPILERS[model, db] = Query(model).get_compiler(using=db)
    return compiler


def _single_params(prefix_exprs, leafs, model, db, connection):
    """prefix params (exists()'s Value(1)) + leaf params, memoized per
    (db, exprs) / (struct, db, value) respectively."""
    try:
        # Exact keys (exists()'s Value(1) today): `==` would let Value(1.0) share Value(1)'s slot.
        pkey = (db, tuple(_exact_expr_key(e) for e in prefix_exprs))
        prefix = _PREFIX_MEMO.get(pkey, _MISS)
    except TypeError:
        pkey = None
        prefix = _MISS
    if prefix is _MISS:
        prefix = prefix_params(prefix_exprs, connection)
        if pkey is not None:
            _PREFIX_MEMO.put(pkey, prefix)
    if prefix is UNEXTRACTABLE:
        return UNEXTRACTABLE
    return prefix + _lazy_params(leafs, _param_compiler(model, db), connection, db)


def _realize_pinned(lqs, db, pins):
    """lqs._realize() with the caller's resolved database pinned (see _lazy_fill): a stock
    count()/exists() on the realized queryset must not ask the router a second time."""
    qs = lqs._realize()
    if qs._db is None:
        qs._db = db
        pins.append(qs)
    return qs


def _lazy_single(lqs, kind):
    db = lqs.db
    pins = []
    try:
        return _single(lqs, kind, db, pins)
    finally:
        for qs in pins:  # later evaluations consult the router themselves, as stock does
            qs._db = None


# (model, db, kind, "annotated", lazy shape) -> LEFT_TO_DJANGO | True: whether count()/exists()
# over an annotated chain of this shape is one mint_count()/mint_exists() can serve.
_ANN_SINGLE = ShapeCache(kind="shapes")


def _annotation_params(model, db, connection, ann_exprs):
    """The params the annotations alone put in the select (memoized per expr), or None (truthy:
    "has params") when they don't compile on their own."""
    try:
        return _lazy_params((), _param_compiler(model, db), connection, db, ann_exprs)
    except Exception:  # noqa: BLE001 - any compile error: answer "has params", the safe side
        return [None]


def _has_aggregate_annotation(lqs):
    return any(
        res.contains_aggregate
        for op in lqs._lazy_ops
        if op[0] == "annotate"
        for _alias, _raw, res in op[1]
    )


def _single(lqs, kind, db, pins):
    """count()/exists() on a lazy qs via the shape cache - no Query, no
    get_aggregation() clone, no as_sql() on a hit.

    Miss: replay ops, verify lazy_shape[:8] and the joins [13] against query_shape(), run the
    stock call under QS_CAPTURE and verify lazily-derived params match
    Django's captured params. Mismatch → _LAZY_LEFT → materialize forever."""
    connection = connections[db]
    built = _lazy_built(lqs, connection, db)
    qs = None
    if built is _UNSEEN:
        # First sight: plain stock (the second sight builds this chain's shape and captures).
        qs = _realize_pinned(lqs, db, pins)
        with stock_execute():
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
    if built is _NO_SHAPE:
        qs = _realize_pinned(lqs, db, pins)
        if _has_aggregate_annotation(lqs):
            with stock_execute():
                return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        return qs.count() if kind == "count" else qs.exists()
    shape, leafs, _vkind, ann_exprs = built
    whole = False
    if ann_exprs and not shape[-3] and not _annotation_params(lqs.model, db, connection, ann_exprs):
        # An annotated chain whose annotations put no params in the SQL (F, Sum("x"), Count, Lower...):
        # its count()/exists() SQL - GROUP BY, the wrapping subquery and all - is a function of the
        # whole lazy shape, and its params are the filters' alone, in where/having order
        # (_ops_leafs_ann). Keyed by the whole shape and verified against Django's captured params
        # like a sliced count. Annotations with params stay below: where those land (the select,
        # GROUP BY, both) is not something the leaf order describes.
        whole = True
    if ann_exprs and not whole:
        # count()/exists() over annotated queries wraps the GROUP BY in a
        # subquery - stock machinery handles the rewrite. mint_count()/mint_exists() can still
        # cache some of them (non-aggregate annotations); the rest are left to Django for good,
        # and once this chain's shape is known to be one of those, skip their attempt (a
        # query_shape() walk, a capture, mint_execute_sql()'s own shape walk) entirely.
        akey = (lqs.model, db, kind, "annotated", shape)
        qs = _realize_pinned(lqs, db, pins)
        verdict = _ANN_SINGLE.get(akey)
        if verdict is LEFT_TO_DJANGO:
            # Not under stock_execute(): the query stock compiles may still be one
            # mint_execute_sql() serves from its own cache (an exists() whose annotation it drops).
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        if _has_aggregate_annotation(lqs):
            # A GROUP BY query (wrapped, for count()), which mint_execute_sql() has no shape for:
            # stock, without building one.
            with stock_execute():
                return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
        result = qs.count() if kind == "count" else qs.exists()
        if verdict is None:
            # Decided once per shape, and only once mint_count()/mint_exists() have decided
            # it themselves: whether they serve it (then keep calling them) or left it to
            # Django. Their first sights run plain and capture nothing, so an empty entry is
            # no verdict yet - recording True then kept a shape they later left to Django
            # paying for their attempt on every call.
            real = query_shape(qs.query, connection)
            if real is None:
                _ANN_SINGLE.put(akey, LEFT_TO_DJANGO)
            else:
                entry = SHAPE_CACHE.get(single_key(qs.model, db, kind, real))
                if entry is not None:
                    _ANN_SINGLE.put(akey, LEFT_TO_DJANGO if entry is LEFT_TO_DJANGO else True)
        return result
    if shape[-3]:
        # DISTINCT changes count()'s and exists()'s SQL; their cache keys don't carry it.
        qs = _realize_pinned(lqs, db, pins)
        return qs.count() if kind == "count" else qs.exists()
    sliced_count = False
    if whole:
        key = (lqs.model, db, kind + "_annotated", shape)
        verified = len(shape)
        prefix_exprs = () if kind == "count" else (Value(1),)
        empty = 0 if kind == "count" else False
        stock = STOCK_COUNT if kind == "count" else STOCK_EXISTS
    elif kind == "count":
        if shape[-2] or shape[-1] is not None:
            sliced_count = True
            # A sliced count wraps the sliced query in a subquery, ordering included: its SQL
            # depends on the whole shape (the limits are literals in the text, not params).
            key = (lqs.model, db, "count_sliced", shape)
            verified = len(shape)
        else:
            # The join conditions (13) as well as the where: on a self-relation they are all
            # that tells parent (parent_id = T2.id) from children (id = T2.parent_id).
            key = (lqs.model, db, "count", shape[:8], shape[13])
            verified = 8
        prefix_exprs = ()
        empty = 0
        stock = STOCK_COUNT
    else:
        key = (lqs.model, db, "exists", shape[:8] + shape[-2:], shape[13])
        verified = 8
        prefix_exprs = (Value(1),)
        empty = False
        stock = STOCK_EXISTS
    if key not in _LAZY_LEFT:
        entry = SHAPE_CACHE.get(key)
        if entry is LEFT_TO_DJANGO:
            return stock(_realize_pinned(lqs, db, pins))
        if entry is not None:
            if entry[0] is None:
                return empty
            try:
                params = _single_params(prefix_exprs, leafs, lqs.model, db, connection)
            except EmptyResultSet:
                return empty
            if params is UNEXTRACTABLE:
                return stock(_realize_pinned(lqs, db, pins))
            val = fetch_one(connection, entry[0], tuple(params))
            if kind == "exists":
                return bool(val)
            return val[0] if val else 0
        # Miss: verify the lazy shape against the realized query, then
        # capture stock's SQL the same way single_capture() does.
        qs = _realize_pinned(lqs, db, pins)
        real_shape = query_shape(qs.query, connection)
        if (
            real_shape is not None
            and real_shape[:verified] == shape[:verified]
            and real_shape[13] == shape[13]
        ):
            # Only a sliced count may capture a count() that wraps a subquery: a grouped one
            # looks the same, and its SQL depends on ordering, which the plain count key omits.
            cap: dict = {"whole": True} if whole else {"wrapped": True} if sliced_count else {}
            QS_CAPTURE.current = cap
            try:
                result = stock(qs)
            finally:
                QS_CAPTURE.current = None
            if "sql" in cap:
                try:
                    extracted = _single_params(prefix_exprs, leafs, lqs.model, db, connection)
                except EmptyResultSet:
                    extracted = None
                if (
                    extracted is not None
                    and extracted is not UNEXTRACTABLE
                    and same_values(list(cap["params"]), extracted)
                ):
                    SHAPE_CACHE.put(key, (cap["sql"],))
                else:
                    _LAZY_LEFT.add(key)
            elif shape_matches_nothing(shape):
                SHAPE_CACHE.put(key, (None,))
            else:
                # mint_execute_sql never captured - it's unpatched or the
                # inner query isn't SINGLE-shapeable; either way this key
                # can never hit, so don't pay the verify again.
                _LAZY_LEFT.add(key)
            return result
        _LAZY_LEFT.add(key)
    qs = qs if qs is not None else _realize_pinned(lqs, db, pins)
    if whole and _has_aggregate_annotation(lqs):
        with stock_execute():
            return STOCK_COUNT(qs) if kind == "count" else STOCK_EXISTS(qs)
    return qs.count() if kind == "count" else qs.exists()


def _realized_call(name, sync=()):
    """A LazyQuerySet method that hands the call to the realized queryset in one step.

    Inherited, `QuerySet.update()` (say) runs against the LazyQuerySet: every `self.query`,
    `self._chain()` and attribute write goes through the lazy indirection on its way to the
    real queryset, which made chains ending in a write slower than stock. `sync` names the
    attributes stock sets on `self` (update() sets _for_write, clears _result_cache) - copied
    back so the lazy queryset is left exactly as stock leaves its own.
    """

    def method(self, *args, **kwargs):
        target = self._realize()
        result = getattr(QuerySet, name)(target, *args, **kwargs)
        for attr in sync:
            object.__setattr__(self, attr, getattr(target, attr))
        return result

    method.__name__ = name
    method.__qualname__ = f"LazyQuerySet.{name}"
    method.__doc__ = getattr(QuerySet, name).__doc__
    return method


class LazyQuerySet(QuerySet):
    """A QuerySet that records whitelisted ops instead of building a Query.

    Constructed either lazily (base queryset + op tuple) or clone-style
    (model=/query=/using=/hints= kwargs, e.g. deepcopy()), in which case it
    materializes immediately. Every method not overridden here works because
    .query and _chain()/_clone() materialize transparently.
    """

    _iterable_class: Any  # ModelIterable / ValuesIterable / (Flat)ValuesListIterable
    _lazy_stock_class = QuerySet  # what stock's queryset would be (see _custom_lazy_class)

    def __init__(self, base=None, ops=(), model=None, query=None, using=None, hints=None):
        if base is None or not ops or type(ops) is not tuple:
            # Clone-style construction: stand up a fully materialized qs. A project's method may
            # do it too, as `type(self)(self.model, self.query, ...)`: stock's positional order.
            if base is not None:
                using = using if model is None else model
                hints = hints if query is None else query
                model, query = base, ops or None
            self._lazy_base = None
            self._lazy_ops = ()
            self._lazy_built = None
            self._lazy_query = query
            self._realized = (
                self._lazy_stock_class(model=model, query=query, using=using, hints=hints)
                if model is not None
                else None
            )
            self.model = model
            self._db = using
            self._hints = hints or {}
            self._result_cache: list | None = None
            self._sticky_filter = False
            self._for_write = False
            self._cloning_enabled = True
            self._prefetch_related_lookups: tuple = ()
            self._prefetch_done = False
            self._known_related_objects = {}
            self._iterable_class = ModelIterable
            self._fields = None
            self._fetch_mode = DEFAULT_FETCH_MODE
            self._defer_next_filter = False
            return
        # One __dict__ write instead of ~20 setattr calls: this class overrides __setattr__
        # (to forward writes to a realized qs), and nothing is realized yet at construction.
        fields = getattr(base, "_fields", None)
        iterable_class = base._iterable_class
        # values()/values_list() ops determine the iterable class; the chain
        # always builds on _lazy_base (the pristine qs), so derive from ops.
        prefetch: tuple = ()
        for op in ops:
            if op[0] == "prefetch":
                prefetch = () if op[1] == (None,) else prefetch + op[1]
            elif op[0] == "values":
                fields = op[1]
                iterable_class = ValuesIterable
            elif op[0] == "values_list":
                fields = op[1]
                iterable_class = FlatValuesListIterable if op[2] else ValuesListIterable
        # A fresh instance's __dict__ is empty: replace it outright (object.__setattr__ skips
        # the override).
        _SET_DICT(
            self,
            "__dict__",
            {
                "_lazy_base": base,
                "_lazy_ops": ops,
                "_lazy_built": None,
                "_lazy_query": None,
                "_realized": None,
                "model": base.model,
                "_db": base._db,
                "_hints": base._hints,
                "_result_cache": None,
                "_sticky_filter": getattr(base, "_sticky_filter", False),
                "_for_write": base._for_write,
                "_cloning_enabled": getattr(base, "_cloning_enabled", True),
                "_defer_next_filter": getattr(base, "_defer_next_filter", False),
                "_prefetch_related_lookups": prefetch,
                "_prefetch_done": False,
                "_known_related_objects": getattr(base, "_known_related_objects", {}),
                "_iterable_class": iterable_class,
                "_fields": fields,
                "_fetch_mode": getattr(base, "_fetch_mode", None),
            },
        )

    # Query-set state _realize() copies onto the realized qs. If the realize
    # already happened (stock internals chain through clone.query.set_values,
    # then assign clone._iterable_class), writes must propagate or the
    # realized qs keeps a stale iterable/mask pair.
    _REALIZED_ATTRS = frozenset(
        {
            "_fields",
            "_fetch_mode",
            "_known_related_objects",
            "_prefetch_related_lookups",
            "_for_write",
            "_db",
            "_hints",
            "_iterable_class",
            "_sticky_filter",
            "_defer_next_filter",
            "_result_cache",
            "_prefetch_done",
        }
    )

    def __setattr__(self, name, value):
        realized = self.__dict__.get("_realized")
        if realized is not None and name in LazyQuerySet._REALIZED_ATTRS:
            setattr(realized, name, value)
        super().__setattr__(name, value)
        if realized is not None and name not in _LAZY_STATE and name in self.__dict__:
            realized.__dict__[name] = value  # an attribute of the project's own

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
        if self._realized is not None:
            self._realized.query = q

    def _realize(self):
        """Replay the recorded ops onto a real queryset."""
        if self._realized is None:
            if self._lazy_base is None:
                self._realized = self._lazy_stock_class(
                    model=self.model, query=self._lazy_query, using=self._db
                )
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
                elif kind == "distinct":
                    qs = _STOCK_DISTINCT(qs)
                elif kind == "prefetch":
                    qs = _STOCK_PREFETCH(qs, *op[1])
                elif kind == "only":
                    qs = _STOCK_ONLY(qs, *op[1])
                elif kind == "defer":
                    qs = _STOCK_DEFER(qs, *op[1])
                elif kind == "values":
                    qs = _STOCK_VALUES(qs, *op[1])
                elif kind == "values_list":
                    qs = _STOCK_VALUES_LIST(qs, *op[1], flat=op[2], named=op[3])
                elif kind == "select_related":
                    qs = _STOCK_SELECT_RELATED(qs, *op[1])
                elif kind == "sr_clear":
                    qs = _STOCK_SELECT_RELATED(qs, None)
                elif kind == "annotate":
                    # The record path already ran check_alias()/add_annotation
                    # validation (and emitted its warnings) on a scratch
                    # query; replaying onto the real qs mustn't re-warn.
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        for alias, raw, resolved in op[1]:
                            try:
                                qs = (_STOCK_ANNOTATE if op[2] else _STOCK_ALIAS)(
                                    qs, **{alias: raw}
                                )
                            except Exception:  # noqa: BLE001 - see below
                                # Raw F() refs consumed call-time state
                                # (register_lookup contexts, ...) - replay the
                                # record-time resolved expr instead.
                                qs = (_STOCK_ANNOTATE if op[2] else _STOCK_ALIAS)(
                                    qs, **{alias: resolved}
                                )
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
            if len(self.__dict__) > len(_LAZY_STATE):
                # Attributes a project put on this queryset: its iterable class may read them.
                for name in self.__dict__.keys() - _LAZY_STATE:
                    qs.__dict__[name] = self.__dict__[name]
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
        # An aggregate annotation sets query.group_by, which cancels default
        # ordering's guarantee in QuerySet.ordered.
        has_group_by = False
        for op in self._lazy_ops:
            if op[0] == "order_by":
                order_by = op[1]
                if not op[1]:
                    default_ordering = False
            elif op[0] == "annotate" and not has_group_by:
                has_group_by = any(getattr(e, "contains_aggregate", False) for _a, _r, e in op[1])
        model = self.model
        assert model is not None  # a lazily built queryset always has its model
        return bool(order_by or (default_ordering and not has_group_by and model._meta.ordering))

    def _fetch_all(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is None:
            # Once materialized (or externally mutated through .query), the
            # realized queryset is authoritative.
            db = None
            if self._realized is not None:
                rows: Any = _REALIZE
            else:
                db = self.db  # the one router call: qs.db is a property that asks it
                rows = _lazy_rows(self, db)
            if rows is _REALIZE or rows is _UNSEEN:
                qs = self._realize()
                # A chain the lazy path gave back already asked the router: pin its answer for
                # the stock fetch, as _realize_pinned() does for count()/exists().
                pinned = db is not None and qs._db is None
                if pinned:
                    qs._db = db
                try:
                    if rows is _UNSEEN:
                        with plain_compile():
                            QuerySet._fetch_all(qs)
                    else:
                        QuerySet._fetch_all(qs)  # not qs's own override: that is what called us
                finally:
                    if pinned:
                        qs._db = None
                self.__dict__.update(qs.__dict__)
                self._lazy_query = qs.query
            else:
                self._result_cache = rows
        if self._prefetch_related_lookups and not self._prefetch_done:
            self._prefetch_related_objects()

    def iterator(self, chunk_size=None):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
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
        if self._realized is None and use_chunked_fetch and not self._prefetch_related_lookups:
            # QuerySet._iterator()'s iterable fetches `chunk_size or 2000` rows at a time.
            it = _lazy_iter(self, db, chunk_size or 2000)
            if it is not None:
                return it
        # The rest of stock's iterator(): its own router call is the one just made above.
        return self._realize()._iterator(use_chunked_fetch, chunk_size)

    def count(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is not None:
            return len(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "count")
        return self._realized.count()

    def exists(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._result_cache is not None:
            return bool(self._result_cache)
        if self._realized is None:
            return _lazy_single(self, "exists")
        return self._realized.exists()

    def values(self, *fields, **expressions):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._realized is not None:
            return _STOCK_VALUES(self._realize(), *fields, **expressions)
        if not self._cloning_enabled:
            target = self._realize()
            return _STOCK_VALUES(target, *fields, **expressions)
        if expressions:
            # values(**expr) annotates - out of lazy scope.
            return _stock_values_expressions(self._realize(), fields, expressions)
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES(self._realize(), *fields)
        if self._prefetch_related_lookups:
            return _STOCK_VALUES(self._realize(), *fields)
        lqs = type(self)(self._lazy_base, self._lazy_ops + (("values", fields),))
        lqs._fields = fields
        lqs._iterable_class = ValuesIterable
        return lqs

    def values_list(self, *fields, flat=False, named=False):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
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
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        if _resolve_values_fields(self.model, fields) is None:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat)
        if self._prefetch_related_lookups:
            return _STOCK_VALUES_LIST(self._realize(), *fields, flat=flat, named=named)
        lqs = type(self)(self._lazy_base, self._lazy_ops + (("values_list", fields, flat, named),))
        lqs._fields = fields
        lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
        return lqs

    def select_related(self, *fields):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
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
        if self._realized is not None or (
            self._fetch_mode is not DEFAULT_FETCH_MODE and _tracks_peers(self)
        ):
            # FETCH_PEERS + select_related() reads go stock: no point recording them.
            return self._realize().select_related(*fields)
        op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
        return type(self)(self._lazy_base, self._lazy_ops + (op,))

    # Writes (always stock: see mode.py) and terminals the lazy layer never serves.
    update = _realized_call("update", sync=("_for_write", "_result_cache"))
    _update = _realized_call("_update", sync=("_result_cache",))
    delete = _realized_call("delete", sync=("_result_cache",))
    _raw_delete = _realized_call("_raw_delete")
    select_for_update = _realized_call("select_for_update")
    aggregate = _realized_call("aggregate")
    union = _realized_call("union")
    intersection = _realized_call("intersection")
    difference = _realized_call("difference")
    extra = _realized_call("extra")

    def all(self):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        if self._realized is None:
            return type(self)(self._lazy_base, self._lazy_ops)
        return self._realized.all()

    def _first_last_target(self):
        """The queryset first()/last() slice, or None to leave the call to stock.

        Mirrors QuerySet.first(): `self` when it is ordered (or default ordering was switched
        off), else self ordered by pk - decided from the recorded ops, without realizing a
        Query. Anything that needs the real query (realized, sliced, cloning disabled, an
        annotation that may add GROUP BY and so needs Django's aggregation check) is stock's."""
        if (
            self._realized is not None
            or not self._cloning_enabled
            or self._defer_next_filter
            or _ops_sliced(self._lazy_ops)
        ):
            return None
        if self.ordered:
            return self, True
        # Django 6.1 added `or not self.query.default_ordering` to first()/last(): an explicit
        # order_by() (no ordering at all) is honoured instead of forcing pk ordering.
        if _FIRST_LAST_HONORS_NO_ORDERING and any(
            op[0] == "order_by" and not op[1] for op in self._lazy_ops
        ):
            return self, True
        if any(op[0] == "annotate" for op in self._lazy_ops):
            return None
        return self, False

    def first(self):
        """Return the first object of a query or None if no match is found."""
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        target = self._first_last_target()
        if target is None:
            return _STOCK_FIRST(self)
        queryset = self if target[1] else self.order_by("pk")
        for obj in queryset[:1]:
            return obj

    def last(self):
        """Return the last object of a query or None if no match is found."""
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
        target = self._first_last_target()
        if target is None:
            return _STOCK_LAST(self)
        queryset = self.reverse() if target[1] else self.order_by("-pk")
        for obj in queryset[:1]:
            return obj

    def __getitem__(self, k):
        if MODE.depth:
            self._realize()  # stock mode (writes): every path below then defers to stock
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
            return type(self)(self._lazy_base, self._lazy_ops + (("slice", k.start, k.stop),))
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


# The instance attributes every LazyQuerySet has; any other was put there by a project.
_LAZY_STATE = frozenset(LazyQuerySet().__dict__)


def _in_stock_mode(stock, qs, *args, **kwargs):
    """`stock(qs, ...)` on a real queryset: a builder called in stock mode (inside a write)."""
    return stock(qs._realize() if isinstance(qs, LazyQuerySet) else qs, *args, **kwargs)


def mint_filter(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_FILTER, self, *args, **kwargs)
    return _lazy_or_stock(self, "filter", _STOCK_FILTER, args, kwargs)


def mint_exclude(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_EXCLUDE, self, *args, **kwargs)
    return _lazy_or_stock(self, "exclude", _STOCK_EXCLUDE, args, kwargs)


def _is_iterator(v):
    """A self-iterable (generator, map, iter()) - one pass, then exhausted.
    Leaf resolution probes instantiate lookups whose prep iterates the rhs;
    if resolution then bails - or the op records - stock must still see the
    values, so iterators are materialized before resolution."""
    if isinstance(v, QuerySet):
        # Not an iterator, and asking a LazyQuerySet for an attribute it lacks realizes it.
        return False
    return hasattr(v, "__next__") and hasattr(v, "__iter__")


def _norm_q(q):
    """q, or a clone with iterator leaf rhs replaced by lists. The clone
    keeps the user's Q untouched (it may be reused)."""
    need = False
    children = []
    for child in q.children:
        if isinstance(child, Q):
            sub = _norm_q(child)
            children.append(sub)
            need = need or sub is not child
        elif isinstance(child, tuple) and len(child) == 2 and _is_iterator(child[1]):
            children.append((child[0], list(child[1])))
            need = True
        else:
            children.append(child)
    if not need:
        return q
    clone = q.copy()
    clone.children = children
    return clone


# Exact types that are neither subqueries nor iterators: the per-value checks below skip them.
_PLAIN_RHS = frozenset(
    (
        int,
        str,
        bool,
        float,
        type(None),
        list,
        tuple,
        Decimal,
        UUID,
        datetime.date,
        datetime.datetime,
    )
)


def _lazy_or_stock(qs, kind, stock, args, kwargs, lazy_class=None):
    # A subquery value (OuterRef, a queryset for __in, Exists/Subquery) never records: skip the
    # resolution attempt. isinstance only - probing a LazyQuerySet would realize it. Inline loops:
    # this runs on every filter().
    subquery = False
    iterators = False
    for v in kwargs.values():
        if type(v) in _PLAIN_RHS:
            continue
        if isinstance(v, _SUBQUERY_TYPES):
            subquery = True
            break
        if not iterators and _is_iterator(v):
            iterators = True
    else:
        for a in args:
            if isinstance(a, _SUBQUERY_TYPES):
                subquery = True
                break
    # A queryset in the deferred-filter pipeline (related_descriptors) or
    # with cloning disabled keeps stock semantics; flags travel to the
    # realized object for the call.
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if not getattr(qs, "_cloning_enabled", True):
            # Cloning-disabled filter mutates self's query and returns self.
            q = Q(*args, **kwargs)
            qs.query.add_q(~q if kind == "exclude" else q)
            return qs
        if qs._realized is not None or subquery:
            return stock(qs._realize(), *args, **kwargs)
        sliced = _ops_sliced(qs._lazy_ops)
        clean = True
        ann = _ann_exprs(qs._lazy_ops)
    else:
        if not getattr(qs, "_cloning_enabled", True) or subquery:
            return stock(qs, *args, **kwargs)
        if lazy_class is None and (lazy_class := _lazy_class_for(qs)) is None:
            # Nothing can record on this base: stock does its own validation (same raises,
            # slice check included), so skip resolving the kwargs.
            return stock(qs, *args, **kwargs)
        sliced = qs.query.is_sliced
        clean = True
        ann = None
    if (args or kwargs) and sliced:
        raise TypeError("Cannot filter a query once a slice has been taken.")
    # Materialize iterator rhs before resolution: spec probes (In, Range and
    # friends iterate the rhs in their ctor) would otherwise leave exhausted
    # iterators for the stock fallback or the recorded op's replay.
    if iterators:
        kwargs = {name: list(v) if _is_iterator(v) else v for name, v in kwargs.items()}
    if args:
        args = tuple(_norm_q(a) if isinstance(a, Q) else a for a in args)
    resolved = _resolve_specs(qs.model, kwargs, ann) if kwargs else ((), dict(kwargs))
    ok = resolved is not None
    if ok:
        q_items = []
        for arg in args:
            if not isinstance(arg, Q):
                ok = False
                break
            tree = _resolve_q(qs.model, arg, ann)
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
        return type(qs)(qs._lazy_base, qs._lazy_ops + (op,))
    assert lazy_class is not None  # a plain base that can't record returned above
    return lazy_class(qs, (op,))


# Stock values(**expressions) calls self.annotate(**expressions) internally. Left alone, that
# lands in our patched annotate: it records a lazy annotate op, keys the expressions, and then
# stock's `.query` access realizes it straight away - all wasted, and the result is the same
# stock queryset. This flag makes that one nested annotate go straight to stock.
_NESTED = threading.local()


def _stock_values_expressions(target, fields, expressions):
    _NESTED.stock_annotate = True
    try:
        return _STOCK_VALUES(target, *fields, **expressions)
    finally:
        _NESTED.stock_annotate = False


def mint_annotate(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ANNOTATE, self, *args, **kwargs)
    if getattr(_NESTED, "stock_annotate", False):
        _NESTED.stock_annotate = False  # only the immediate call; expressions may nest others
        return _STOCK_ANNOTATE(self, *args, **kwargs)
    return _lazy_annotate(self, args, kwargs, True)


def mint_alias(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ALIAS, self, *args, **kwargs)
    return _lazy_annotate(self, args, kwargs, False)


_FIELD_NAMES = {}


def _field_names(model):
    """_annotate()'s `names` set: every (name, attname) pair on the model,
    for the annotation-alias-vs-field conflict check."""
    names = _FIELD_NAMES.get(model)
    if names is None:
        names = _FIELD_NAMES[model] = set(
            chain.from_iterable(
                (f.name, f.attname) if hasattr(f, "attname") else (f.name,)
                for f in model._meta.get_fields()
            )
        )
    return names


def _expr_key(expr):
    """(type, identity) - Expression.identity is Django's constructor-args
    signature, so Trunc(kind)/Extract(tzinfo) variants don't collide.
    BAD_DETAIL when identity is missing or unhashable - such ops_sig keys
    simply aren't memoized."""
    try:
        return _exact_expr_key(expr)
    except (AttributeError, TypeError):
        return BAD_DETAIL


# Keyed on (model, prior aliases+expr keys, new aliases+expr keys, select), holding
# the exception or None: add_annotation()'s resolve_expression() raises at
# .annotate() call time (bad F refs, aggregate-in-aggregate, unresolvable
# names), so replaying it on a scratch Query reproduces the exact raises.
_ANN_CHECK = ShapeCache()


def _check_annotations(model, prior, items, select):
    """Resolve the new annotations on a scratch Query, or raise whatever
    add_annotation() raises. Returns {alias: resolved_expr} for the new
    items.

    Two reasons the op must store the RESOLVED exprs rather than the raw
    user args:
    - resolve_expression() runs at annotate() call time in stock; time-bound
    state it consumes (register_lookup contexts, the current queryset's
      annotations) is gone by eval, so the replay must re-resolve already-
      resolved exprs, not raw F() strings.
    - resolve_ref() hands other exprs the entries of query.annotations;
      raw F() objects there lack output_field/contains_aggregate and break
      downstream resolution.
    prior = (alias, expr, select) triples from earlier annotate ops."""
    key = (
        model,
        tuple((a, _expr_key(e), s) for a, e, s in prior),
        tuple((a, _expr_key(e)) for a, e in items),
        select,
    )
    if any(k is BAD_DETAIL for part in key[1:3] for k in (p[1] for p in part)):
        # An expression without an exact key: one shared sentinel would make every such
        # annotation another's memo slot (and serve its resolved expressions). Don't memoize.
        key = None
        ent = _MISS
    else:
        try:
            ent = _ANN_CHECK.get(key, _MISS)
        except TypeError:
            key = None
            ent = _MISS
    if ent is _MISS:
        q = Query(model)
        try:
            # add_annotation() warns/raises per call (check_alias, % alias
            # deprecation); the record path handles that timing - suppress
            # the scratch's copies so only the raises are reproduced here.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for a, e, s in prior:
                    q.add_annotation(e, a, select=s)
                for a, e in items:
                    q.add_annotation(e, a, select=select)
        except Exception as exc:  # noqa: BLE001 - replay whatever stock raises, verbatim
            ent = exc
        else:
            ent = q.annotations
        if key is not None:
            _ANN_CHECK.put(key, ent)
    if isinstance(ent, BaseException):
        raise ent
    return ent


_SCRATCH_QUERIES: dict = {}  # model -> a Query to run Query.check_alias() on (one per model class)


_SUBQUERY_TYPES = (QuerySet, Query, Subquery, OuterRef, ResolvedOuterRef)  # Exists is a Subquery
_LEAF_EXPRS = frozenset((Value, Col))  # no source expressions: skip the call


def _has_subquery(exprs):
    """Some expr in exprs is, or contains, a subquery (Subquery/Exists, a queryset used as an
    expression, an OuterRef). query_shape() never accepts one, so a chain annotated with it always
    ends up rebuilt the stock way: recording it lazily is wasted work. Walks source expressions
    and Q trees iteratively (it runs on every annotate); a container it doesn't know is reported
    as False, which only costs the lazy detour."""
    stack = list(exprs)
    while stack:
        expr = stack.pop()
        if isinstance(expr, _SUBQUERY_TYPES):
            return True
        if isinstance(expr, Q):
            for child in expr.children:
                stack.append(child[1] if isinstance(child, tuple) else child)  # noqa: PERF401 - a loop beats extend(genexpr) here
        elif isinstance(expr, Expression) and type(expr) not in _LEAF_EXPRS:
            stack.extend(expr.get_source_expressions())
    return False


def _lazy_annotate(qs, args, kwargs, select):
    stock = _STOCK_ANNOTATE if select else _STOCK_ALIAS
    if getattr(qs, "_defer_next_filter", False):
        target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
        target._defer_next_filter = True
        return stock(target, *args, **kwargs)
    if _has_subquery((*args, *kwargs.values())):
        return stock(qs._realize() if isinstance(qs, LazyQuerySet) else qs, *args, **kwargs)
    if isinstance(qs, LazyQuerySet):
        if (
            not getattr(qs, "_cloning_enabled", True)
            or qs._realized is not None
            or qs._lazy_base is None
        ):
            return stock(qs._realize(), *args, **kwargs)
        ops = qs._lazy_ops
        # annotate() after a slice wraps the limited query - realize.
        if _ops_sliced(ops):
            return stock(qs._realize(), *args, **kwargs)
        prior = tuple((a, e, op[2]) for op in ops if op[0] == "annotate" for a, _raw, e in op[1])
    else:
        if (
            not getattr(qs, "_cloning_enabled", True)
            or qs.query.is_sliced
            or (lazy_class := _lazy_class_for(qs)) is None
        ):
            return stock(qs, *args, **kwargs)
        ops = ()
        prior = ()
    # _annotate()'s call-time raises, in stock order.
    invalid = sorted(
        str(a) for a in args + tuple(kwargs.values()) if not hasattr(a, "resolve_expression")
    )
    if invalid:
        raise TypeError(f"QuerySet.annotate() received non-expression(s): {', '.join(invalid)}.")
    annotations = {}
    for arg in args:
        try:
            if arg.default_alias in kwargs:
                raise ValueError(
                    f"The named annotation '{arg.default_alias}' conflicts with the "
                    "default name for another annotation."
                )
        except (TypeError, AttributeError):
            raise TypeError("Complex annotations require an alias") from None
        annotations[arg.default_alias] = arg
    annotations.update(kwargs)
    # _annotate() checks conflicts against qs._fields when set - a values()
    # mask shrinks the namespace (annotate(num=...) after values('pk') is
    # legal because 'num' isn't selected).
    names = qs._fields if qs._fields is not None else _field_names(qs.model)
    for alias, annotation in annotations.items():
        if alias in names:
            raise ValueError(f"The annotation '{alias}' conflicts with a field on the model.")
        if isinstance(annotation, FilteredRelation):
            # Filtered-relation joins are their own bookkeeping - stock.
            target = qs._realize() if isinstance(qs, LazyQuerySet) else qs
            return stock(target, *args, **kwargs)
    # check_alias()'s pattern rejection + % deprecation warning run per
    # call in stock - not memoizable.
    scratch = _SCRATCH_QUERIES.get(qs.model)
    if scratch is None:
        scratch = _SCRATCH_QUERIES[qs.model] = Query(qs.model)  # check_alias() reads no state
    for alias in annotations:
        scratch.check_alias(alias)
    resolved = _check_annotations(qs.model, prior, tuple(annotations.items()), select)
    op = (
        "annotate",
        tuple((alias, expr, resolved[alias]) for alias, expr in annotations.items()),
        select,
    )
    if isinstance(qs, LazyQuerySet):
        return type(qs)(qs._lazy_base, ops + (op,))
    return lazy_class(qs, (op,))


def mint_order_by(self, *field_names):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ORDER_BY, self, *field_names)
    if isinstance(self, LazyQuerySet):
        if not getattr(self, "_cloning_enabled", True):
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
            return type(self)(self._lazy_base, self._lazy_ops + (("order_by", tuple(field_names)),))
        return _STOCK_ORDER_BY(self._realize(), *field_names)
    if self.query.is_sliced:
        raise TypeError("Cannot reorder a query once a slice has been taken.")
    if (lazy_class := _lazy_class_for(self)) and _order_fields_lazy_ok(self, field_names):
        return lazy_class(self, (("order_by", tuple(field_names)),))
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
        except Exception:  # noqa: BLE001 - unknown name: stock raises the FieldError
            return False
        if getattr(field, "is_relation", False) or len(parts) > 1:
            return False
    return True


def mint_select_related(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_SELECT_RELATED, self, *fields)
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.select_related(self, *fields)
    if not getattr(self, "_cloning_enabled", True):
        return _STOCK_SELECT_RELATED(self, *fields)
    if not fields:
        # Deprecated spelling: stock emits the warning at call time.
        return _STOCK_SELECT_RELATED(self, *fields)
    op = ("sr_clear",) if fields == (None,) else ("select_related", tuple(fields))
    if (lazy_class := _lazy_class_for(self)) and not (
        getattr(self, "_fetch_mode", None) is not DEFAULT_FETCH_MODE
        and getattr(self._fetch_mode, "track_peers", False)
    ):
        # (FETCH_PEERS + select_related() reads go stock: recording them would be replayed.)
        return lazy_class(self, (op,))
    return _STOCK_SELECT_RELATED(self, *fields)


def mint_reverse(self):
    if MODE.depth:
        return _in_stock_mode(_STOCK_REVERSE, self)
    if isinstance(self, LazyQuerySet):
        if not getattr(self, "_cloning_enabled", True):
            if _ops_sliced(self._lazy_ops):
                raise TypeError("Cannot reverse a query once a slice has been taken.")
            self.query.standard_ordering = not self.query.standard_ordering
            return self
        if self._realized is not None:
            return _STOCK_REVERSE(self._realize())
        if _ops_sliced(self._lazy_ops):
            raise TypeError("Cannot reverse a query once a slice has been taken.")
        return type(self)(self._lazy_base, self._lazy_ops + (("reverse",),))
    if self.query.is_sliced:
        raise TypeError("Cannot reverse a query once a slice has been taken.")
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("reverse",),))
    return _STOCK_REVERSE(self)


def mint_distinct(self, *field_names):
    if MODE.depth:
        return _in_stock_mode(_STOCK_DISTINCT, self, *field_names)
    if field_names:
        return _STOCK_DISTINCT(self, *field_names)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or _ops_sliced(self._lazy_ops)
        ):
            return _STOCK_DISTINCT(self._realize() if self._realized is not None else self)
        return type(self)(self._lazy_base, self._lazy_ops + (("distinct",),))
    if self.query.is_sliced:
        return _STOCK_DISTINCT(self)
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("distinct",),))
    return _STOCK_DISTINCT(self)


def _deferral(self, kind, names, stock):
    """only()/defer() as a lazy op when the names are plain concrete fields and nothing else has
    deferred yet (a second only()/defer() merges with the first: stock's job)."""
    if not names or not all(_deferrable(self, kind, n) for n in names):
        return stock(self, *names)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or self._fields is not None
            or any(op[0] in ("only", "defer") for op in self._lazy_ops)
        ):
            return stock(self._realize() if self._realized is not None else self, *names)
        return type(self)(self._lazy_base, self._lazy_ops + ((kind, tuple(names)),))
    if (lazy_class := _lazy_class_for(self)) and self._fields is None:
        return lazy_class(self, ((kind, tuple(names)),))
    return stock(self, *names)


def _deferrable(qs, kind, name):
    if not isinstance(name, str) or LOOKUP_SEP in name:
        return False
    if name == "pk":
        return kind == "only"  # defer("pk") is stock's job
    try:
        field = qs.model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return bool(field.concrete) and not field.many_to_many and field.name == name


def mint_only(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_ONLY, self, *fields)
    return _deferral(self, "only", fields, _STOCK_ONLY)


def mint_defer(self, *fields):
    if MODE.depth:
        return _in_stock_mode(_STOCK_DEFER, self, *fields)
    return _deferral(self, "defer", fields, _STOCK_DEFER)


def mint_prefetch_related(self, *lookups):
    """prefetch_related() never touches the Query - it only appends to the queryset's lookups,
    which run after the rows are fetched - so it is a lazy op the shape build ignores."""
    if MODE.depth:
        return _in_stock_mode(_STOCK_PREFETCH, self, *lookups)
    if lookups != (None,) and not (
        lookups and all(isinstance(n, (str, Prefetch)) for n in lookups)
    ):
        return _STOCK_PREFETCH(self, *lookups)
    if isinstance(self, LazyQuerySet):
        if (
            self._realized is not None
            or not getattr(self, "_cloning_enabled", True)
            or self._fields is not None
        ):
            return _STOCK_PREFETCH(
                self._realize() if self._realized is not None else self, *lookups
            )
        return type(self)(self._lazy_base, self._lazy_ops + (("prefetch", lookups),))
    if lazy_class := _lazy_class_for(self):
        return lazy_class(self, (("prefetch", lookups),))
    return _STOCK_PREFETCH(self, *lookups)


def mint_getitem(self, k):
    if MODE.depth:
        return _in_stock_mode(_STOCK_GETITEM, self, k)
    if isinstance(self, LazyQuerySet):
        return LazyQuerySet.__getitem__(self, k)
    if not isinstance(k, (int, slice)) or self._result_cache is not None:
        return _STOCK_GETITEM(self, k)
    if (
        isinstance(k, slice)
        and k.step is None
        and (k.start is None or k.start >= 0)
        and (k.stop is None or k.stop >= 0)
        and (lazy_class := _lazy_class_for(self))
    ):
        return lazy_class(self, (("slice", k.start, k.stop),))
    return _STOCK_GETITEM(self, k)


def _lazy_get_clone(qs, args, kwargs):
    """filter(...).order_by()[:MAX_GET_RESULTS] as lazy ops, or None for stock's get().

    That is what QuerySet.get() builds (clear ordering, LIMIT 21), except that stock reaches
    for `clone.query` along the way and so realizes a full Query for every get(). Only chains
    the lazy layer already accepts qualify, and those can never have distinct fields, a
    combinator or select_for_update - the other branches of stock's get()."""
    if getattr(qs, "_defer_next_filter", False) or not getattr(qs, "_cloning_enabled", True):
        return None
    lazy_class = None
    if isinstance(qs, LazyQuerySet):
        if qs._realized is not None or _ops_sliced(qs._lazy_ops):
            return None
    elif (lazy_class := _lazy_class_for(qs)) is None:
        return None
    clone = _lazy_or_stock(qs, "filter", _STOCK_FILTER, args, kwargs, lazy_class)
    if not isinstance(clone, LazyQuerySet) or clone._realized is not None:
        return None
    # .order_by()[:MAX_GET_RESULTS] on the recorded chain, as one queryset: the same two ops
    # mint_order_by() (no fields always records) and __getitem__ append.
    return type(clone)(
        clone._lazy_base,
        clone._lazy_ops + (("order_by", ()), ("slice", None, MAX_GET_RESULTS)),
    )


def mint_get(self, *args, **kwargs):
    if MODE.depth:
        return _in_stock_mode(_STOCK_GET, self, *args, **kwargs)
    clone = _lazy_get_clone(self, args, kwargs)
    if clone is None:
        return _STOCK_GET(self, *args, **kwargs)
    num = len(clone)
    if num == 1:
        return clone._result_cache[0]
    name = self.model._meta.object_name
    if not num:
        raise self.model.DoesNotExist(f"{name} matching query does not exist.")
    shown = num if num < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise self.model.MultipleObjectsReturned(
        f"get() returned more than one {name} -- it returned {shown}!"
    )


def _name_like(fn, stock, name):
    # Manager methods are created via @wraps() on the QuerySet method;
    # introspection (and tests asserting __name__ parity) must see stock's.
    fn.__name__ = name
    fn.__qualname__ = f"QuerySet.{name}"
    fn.__doc__ = stock.__doc__
    return fn


def mint_values(self, *fields, **expressions):
    if MODE.depth:
        return _in_stock_mode(_STOCK_VALUES, self, *fields, **expressions)
    if isinstance(self, LazyQuerySet):
        return self.values(*fields, **expressions)
    if expressions:
        return _stock_values_expressions(self, fields, expressions)
    if (lazy_class := _lazy_class_for(self)) is None:
        return _STOCK_VALUES(self, *fields)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES(self, *fields)
    lqs = lazy_class(self, (("values", fields),))
    lqs._fields = fields
    lqs._iterable_class = ValuesIterable
    return lqs


def mint_values_list(self, *fields, flat=False, named=False):
    if MODE.depth:
        return _in_stock_mode(_STOCK_VALUES_LIST, self, *fields, flat=flat, named=named)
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
    if (lazy_class := _lazy_class_for(self)) is None:
        return _STOCK_VALUES_LIST(self, *fields, flat=flat, named=named)
    if _resolve_values_fields(self.model, fields) is None:
        return _STOCK_VALUES_LIST(self, *fields, flat=flat)
    lqs = lazy_class(self, (("values_list", fields, flat, named),))
    lqs._fields = fields
    lqs._iterable_class = FlatValuesListIterable if flat else ValuesListIterable
    return lqs


def install_lazy():
    QuerySet.filter = _name_like(mint_filter, _STOCK_FILTER, "filter")
    QuerySet.exclude = _name_like(mint_exclude, _STOCK_EXCLUDE, "exclude")
    QuerySet.order_by = _name_like(mint_order_by, _STOCK_ORDER_BY, "order_by")
    QuerySet.reverse = _name_like(mint_reverse, _STOCK_REVERSE, "reverse")
    QuerySet.distinct = _name_like(mint_distinct, _STOCK_DISTINCT, "distinct")
    QuerySet.only = _name_like(mint_only, _STOCK_ONLY, "only")
    QuerySet.prefetch_related = _name_like(
        mint_prefetch_related, _STOCK_PREFETCH, "prefetch_related"
    )
    QuerySet.defer = _name_like(mint_defer, _STOCK_DEFER, "defer")
    QuerySet.__getitem__ = _name_like(mint_getitem, _STOCK_GETITEM, "__getitem__")
    QuerySet.select_related = _name_like(
        mint_select_related, _STOCK_SELECT_RELATED, "select_related"
    )
    QuerySet.values = _name_like(mint_values, _STOCK_VALUES, "values")
    QuerySet.values_list = _name_like(mint_values_list, _STOCK_VALUES_LIST, "values_list")
    QuerySet.annotate = _name_like(mint_annotate, _STOCK_ANNOTATE, "annotate")
    QuerySet.alias = _name_like(mint_alias, _STOCK_ALIAS, "alias")
    QuerySet.get = _name_like(mint_get, _STOCK_GET, "get")


def uninstall_lazy():
    QuerySet.filter = _STOCK_FILTER
    QuerySet.exclude = _STOCK_EXCLUDE
    QuerySet.order_by = _STOCK_ORDER_BY
    QuerySet.reverse = _STOCK_REVERSE
    QuerySet.distinct = _STOCK_DISTINCT
    QuerySet.only = _STOCK_ONLY
    QuerySet.prefetch_related = _STOCK_PREFETCH
    QuerySet.defer = _STOCK_DEFER
    QuerySet.__getitem__ = _STOCK_GETITEM
    QuerySet.select_related = _STOCK_SELECT_RELATED
    QuerySet.values = _STOCK_VALUES
    QuerySet.values_list = _STOCK_VALUES_LIST
    QuerySet.annotate = _STOCK_ANNOTATE
    QuerySet.alias = _STOCK_ALIAS
    QuerySet.get = _STOCK_GET
