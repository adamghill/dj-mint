"""The SQL parameters of a chain's specs, made by the same process_rhs() calls as_sql() makes."""

import copy
from typing import Any

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db.models.expressions import Col
from django.db.models.lookups import YearLookup
from django.db.models.sql.query import Query
from django.utils import timezone

from ..cache import ShapeCache
from ..single import UNEXTRACTABLE, prefix_params
from .keys import _MISS, _exact_expr_key, _param_vkey
from .resolve import _spec_leaf

# expr -> compiled select-clause params, for the ann_exprs side of
# _lazy_params(). Keyed on the expr objects held alive by _BUILD_MEMO's
# entries (hash is Expression.identity - structural, so equal exprs share).
_ANN_PARAMS_MEMO = ShapeCache()


_PARAMS_EMPTY = "params:emptyresultset"

# (struct, db, value_key) -> params tuple | _PARAMS_EMPTY. Params derive
# deterministically from (lookup, field, value, connection) for whitelisted
# rhs_is_direct_value() leafs; value_key is a content snapshot (the related columns for
# model instances, an itemwise tuple for sequences) so mutating a value can never
# serve stale params.
_PARAMS_MEMO = ShapeCache()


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


def _annotation_params(model, db, connection, ann_exprs):
    """The params the annotations alone put in the select (memoized per expr), or None (truthy:
    "has params") when they don't compile on their own."""
    try:
        return _lazy_params((), _param_compiler(model, db), connection, db, ann_exprs)
    except Exception:  # noqa: BLE001 - any compile error: answer "has params", the safe side
        return [None]
