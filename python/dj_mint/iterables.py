"""QuerySet iterables that hydrate (or convert) rows natively.

install() copies the Mint* __iter__ functions onto Django's own iterable
classes, so those functions must only rely on what every Django iterable
instance has; shared logic lives in module-level helpers, not methods.
"""

import inspect
import operator
from enum import IntEnum
from weakref import ref as weak_ref

import django
from django.db.models import query as django_query
from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
)

from ._djmint import (
    convert_iter,
    fetch_convert,
    fetch_hydrate,
    hydrate_iter,
    hydrate_tree,
)
from .conversion import (
    PASS,
    cached_plan,
    column_signature,
    merged_plan,
    plans_generation,
)
from .eligibility import fetch_mode, ineligible_reason
from .exceptions import IneligibleError
from .execute import (
    cached_compile,
    compile_query,
    execute_compiled,
    execute_native,
)
from .hydration import hydrate_py, hydrate_rust, state_proto
from .mode import MODE
from .shape import shaped_compile
from .specs import flat_query_plan, plain_root_columns, root_spec, tree_query_plan

# The stock __iter__ implementations, captured at import time. Every fallback
# calls these explicitly (never super().__iter__()), so install() can patch the
# stock classes in place without the fallbacks recursing into the fast path.
STOCK_ITER = {
    cls: cls.__dict__["__iter__"]
    for cls in (ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable)
}


def _fall_back(iterable, reason):
    """Iterate the stock way, recording why."""
    iterable.last_reason = reason
    return STOCK_ITER[ModelIterable](iterable)


class HydrateOnlyModelIterable(ModelIterable):
    """ModelIterable with the per-row from_db() replaced by a batched Rust call.

    Django's converters still run; hydration (including the select_related()
    tree) happens in Rust.
    """

    hydrate = staticmethod(hydrate_rust)
    last_reason = None  # set per iteration; handy in tests and benchmarks

    def __iter__(self):
        qs = self.queryset
        if reason := ineligible_reason(qs, allow_select_related=True):
            yield from _fall_back(self, reason)
            return
        self.last_reason = None
        db, query = qs.db, qs.query
        compiler = query.get_compiler(using=db)
        # Compile first: the compiled select is validated before the query runs.
        if (compiled := compile_query(compiler)) is None:
            return
        spec = None
        if query.select_related:
            try:
                spec = root_spec(compiler, qs, db)
            except IneligibleError as e:
                yield from _fall_back(self, str(e))
                return
        elif (plain := plain_root_columns(compiler)) is None:
            yield from _fall_back(self, "unexpected select shape")
            return
        else:
            model, attnames = plain
            proto = state_proto(db, fetch_mode(qs))
        fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
        converters = compiler.get_converters(fields)
        no_conversion = [PASS] * compiler.col_count
        # Iterate the result chunks the way results_iter() does - one element
        # per fetchmany() call - so cursor fetch timing (and server-side cursor
        # lifetime) matches stock Django exactly.
        for row_chunk in execute_compiled(compiler, compiled, self.chunked_fetch, self.chunk_size):
            rows = iter(row_chunk)
            if converters:
                rows = compiler.apply_converters(rows, converters)
            rows = list(rows)
            if spec is None:
                yield from self.hydrate(model, attnames, rows, ModelState, proto)
            else:
                yield from hydrate_tree(spec, rows, no_conversion, [])


class HydrateOnlyPyModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable with the hydration loop in pure Python. Isolates how much of the win needs Rust."""

    hydrate = staticmethod(hydrate_py)


# Django 6.1 skips a known related object whose from-field column is deferred; earlier versions
# read it (a query per row). Mirror whichever this version's ModelIterable does.
try:
    _SKIP_DEFERRED_KNOWN = "attname not in obj.__dict__" in inspect.getsource(
        STOCK_ITER[ModelIterable]
    )
except (OSError, TypeError):
    _SKIP_DEFERRED_KNOWN = django.VERSION >= (6, 1)


def known_related(qs):
    """ModelIterable's known_related_objects list (a related manager's instance), or None.

    Built exactly as stock builds it, once per evaluation."""
    if not qs._known_related_objects:
        return None
    get_field = qs.model._meta.get_field
    known = []
    for field, related_objs in qs._known_related_objects.items():
        attnames = [
            field.attname if from_field == "self" else get_field(from_field).attname
            for from_field in field.from_fields
        ]
        known.append((field, related_objs, attnames, operator.attrgetter(*attnames)))
    return known


def set_known_related(obj, known):
    """ModelIterable's per-row "Add the known related objects to the model" step, verbatim
    (for this Django version: see _SKIP_DEFERRED_KNOWN)."""
    for field, rel_objs, rel_attnames, rel_getter in known:
        # Avoid overwriting objects loaded by, e.g., select_related().
        if field.is_cached(obj):
            continue
        # Avoid fetching potentially deferred attributes that would
        # result in unexpected queries.
        if _SKIP_DEFERRED_KNOWN and any(attname not in obj.__dict__ for attname in rel_attnames):
            continue
        rel_obj_id = rel_getter(obj)
        try:
            rel_obj = rel_objs[rel_obj_id]
        except KeyError:
            pass  # May happen in qs1 | qs2 scenarios.
        else:
            setattr(obj, field.name, rel_obj)


# Django 6.1's QuerySet default fetch mode (FETCH_ONE); None before fetch modes existed.
DEFAULT_FETCH_MODE = getattr(django_query, "DEFAULT_FETCH_MODE", None)


def peer_list(qs):
    """A fresh peers list when qs's fetch mode tracks peers (FETCH_PEERS), else None.
    Callers check `qs._fetch_mode is not DEFAULT_FETCH_MODE` first (no call for the usual qs)."""
    return [] if getattr(fetch_mode(qs), "track_peers", False) else None


def finish_rows(objs, peers, known):
    """Stock ModelIterable's per-row steps after from_db(), in its order, on a finished list:
    peer tracking (one shared list of weakrefs, set on every row's state), then known related
    objects."""
    if peers is not None:
        for obj in objs:
            peers.append(weak_ref(obj))
            obj._state.peers = peers
    if known is not None:
        for obj in objs:
            set_known_related(obj, known)


def finished_rows(objs, peers, known):
    """Yield objs, running stock's per-row steps on each just before it is yielded."""
    for obj in objs:
        if peers is not None:
            peers.append(weak_ref(obj))
            obj._state.peers = peers
        if known is not None:
            set_known_related(obj, known)
        yield obj


def model_plan(iterable):
    """(spec, plan, compiler, compiled) for a model read, a fallback reason
    string, or None when the query can't match any rows."""
    if MODE.depth:
        return "stock mode"
    qs = iterable.queryset
    if reason := ineligible_reason(
        qs,
        allow_select_related=True,
        allow_annotations=True,
        allow_known_related=True,
        allow_peers=True,
    ):
        return reason
    db, query = qs.db, qs.query
    # The shape cache covers cross-queryset reuse (the common case: a fresh
    # queryset per request). Shape-ineligible queries fall back to the
    # per-query cache (iterator() recompiles the same Query on every call) or
    # a plain compile.
    if (hit := shaped_compile(query, db)) is not None:
        compiler, compiled = hit
    elif iterable.chunked_fetch:
        compiler, compiled = cached_compile(query, db)
    else:
        compiler = query.get_compiler(using=db)
        compiled = compile_query(compiler)
    # Related models, annotations and the conversion plan are validated
    # against the compiled select before the query runs.
    if compiled is None:
        return None
    try:
        if query.select_related:
            spec, plan = tree_query_plan(compiler, qs, db)
        else:
            spec, plan = flat_query_plan(compiler, qs, db)
    except IneligibleError as e:
        return str(e)
    if spec is None:
        return "unexpected select shape"
    if plan is None:
        return "conversion plan"
    return spec, plan, compiler, compiled


def _model_list(iterable):
    """MintModelIterable's read as a plain list, for _fetch_all()."""
    planned = model_plan(iterable)
    if isinstance(planned, str):
        iterable.last_reason = planned
        return list(STOCK_ITER[ModelIterable](iterable))
    iterable.last_reason = None
    if planned is None:
        return []
    spec, plan, compiler, compiled = planned
    objs = fetch_hydrate(
        spec,
        plan.native,
        plan.helpers,
        execute_native(compiler, compiled, iterable.chunked_fetch, iterable.chunk_size),
    )
    qs = iterable.queryset
    peers = peer_list(qs) if getattr(qs, "_fetch_mode", None) is not DEFAULT_FETCH_MODE else None
    known = known_related(qs) if qs._known_related_objects else None
    if peers is not None or known is not None:
        finish_rows(objs, peers, known)
    return objs


class MintModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable that also skips Django's per-column converter loop.

    Raw driver rows go straight to Rust, which applies native conversions where
    implemented (JSON, int->bool) and calls the real Django converters otherwise.
    Difference vs HydrateOnlyModelIterable: isolates the converter layer's headroom.
    Handles select_related() via hydrate_tree.
    """

    def __iter__(self):
        planned = model_plan(self)
        if isinstance(planned, str):
            yield from _fall_back(self, planned)
            return
        self.last_reason = None
        if planned is None:
            return
        spec, plan, compiler, compiled = planned
        qs = self.queryset
        known = known_related(qs) if qs._known_related_objects else None
        peers = (
            peer_list(qs) if getattr(qs, "_fetch_mode", None) is not DEFAULT_FETCH_MODE else None
        )
        plain = known is None and peers is None
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            # Server-side chunked reads: RowIter keeps stock's laziness - the
            # cursor is created+executed on the first next() (inside this
            # generator), chunks are fetched on demand, close on exhaustion.
            it = hydrate_iter(
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
                spec,
                plan.native,
                plan.helpers,
            )
            try:
                yield from it if plain else finished_rows(it, peers, known)
            finally:
                # cursor_iter's finally: close on abandonment too (a suspended
                # generator is closed by the GC - RowIter.drop() can't touch
                # Python, so the finally has to).
                it.close()
        else:
            objs = fetch_hydrate(
                spec,
                plan.native,
                plan.helpers,
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
            )
            yield from objs if plain else finished_rows(objs, peers, known)


class ValuesKind(IntEnum):
    """convert_rows() output shape."""

    DICT = 0  # values()
    TUPLE = 1  # values_list()
    FLAT = 2  # values_list(flat=True)


def _values_keys(query):
    """ValuesIterable's dict keys, in select order."""
    if query.selected:
        return list(query.selected)
    return [*query.extra_select, *query.values_select, *query.annotation_select]


def values_plan(iterable, kind):
    """(keys, plan, compiler, compiled) for a values() read, "fallback" when
    the conversion plan can't reproduce apply_converters(), or None when the
    query can't match any rows."""
    if MODE.depth:
        return "stock mode"
    qs = iterable.queryset
    db = qs.db  # once: qs.db asks the router, and stock asks it once per evaluation
    if (hit := shaped_compile(qs.query, db)) is not None:
        compiler, compiled = hit
    elif iterable.chunked_fetch:
        compiler, compiled = cached_compile(qs.query, db)
    else:
        compiler = qs.query.get_compiler(db)
        compiled = compile_query(compiler)
    if compiled is None:
        return None
    keys = _values_keys(qs.query) if kind is ValuesKind.DICT else []
    # The key captures the column layout and output names; converters for
    # non-Col columns are still resolved per query by merged_plan().
    key = (
        kind,
        qs.model,
        tuple(keys),
        column_signature(compiler),
        plans_generation(),
    )
    base, others = cached_plan(compiler.connection, "_dj_mint_col_plans", key, compiler)
    if (plan := merged_plan(compiler, base, others)) is None:
        return "fallback"
    if kind is ValuesKind.DICT and len(plan.ops) < len(keys):
        # The select carried more output names than the plan has columns
        # for (e.g. a combinator query's annotation ordering column);
        # fetch_convert() requires ops >= keys. Stock handles it.
        return "fallback"
    return keys, plan, compiler, compiled


def _values_list(iterable, kind, stock_cls):
    """A values() iterable's read as a plain list, for _fetch_all()."""
    planned = values_plan(iterable, kind)
    if planned is None:
        return []
    if isinstance(planned, str):
        return list(STOCK_ITER[stock_cls](iterable))
    keys, plan, compiler, compiled = planned
    return fetch_convert(
        kind,
        keys,
        plan.native,
        plan.helpers,
        execute_native(compiler, compiled, iterable.chunked_fetch, iterable.chunk_size),
    )


def _values_iter(kind, stock_cls):
    """__iter__ for the raw-fetch values() iterables.

    Eligibility is just "the conversion plan can reproduce apply_converters()";
    there's no model to check. Anything else falls back to the stock iterable.
    """
    stock_iter = STOCK_ITER[stock_cls]

    def __iter__(self):
        planned = values_plan(self, kind)
        if planned is None:
            return
        if isinstance(planned, str):
            yield from stock_iter(self)
            return
        keys, plan, compiler, compiled = planned
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            it = convert_iter(
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
                kind,
                keys,
                plan.native,
                plan.helpers,
            )
            try:
                yield from it
            finally:
                it.close()
        else:
            yield from fetch_convert(
                kind,
                keys,
                plan.native,
                plan.helpers,
                execute_native(compiler, compiled, self.chunked_fetch, self.chunk_size),
            )

    return __iter__


class MintValuesIterable(ValuesIterable):
    """values() dicts built in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.DICT, ValuesIterable)


class MintValuesListIterable(ValuesListIterable):
    """values_list() tuples built in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.TUPLE, ValuesListIterable)


class MintFlatValuesListIterable(FlatValuesListIterable):
    """values_list(flat=True) scalars converted in Rust from raw rows."""

    __iter__ = _values_iter(ValuesKind.FLAT, FlatValuesListIterable)


STOCK_FETCH_ALL = QuerySet._fetch_all

try:
    # Stock _fetch_all() reads chunked (server-side cursor) on some Django
    # versions and eagerly on others; mirror whichever this version does.
    _FETCH_ALL_CHUNKED = "chunked_fetch=True" in inspect.getsource(STOCK_FETCH_ALL)
except (OSError, TypeError):
    _FETCH_ALL_CHUNKED = False


def _materialize(iterable):
    """list(iterable) for _fetch_all(): the native list for the patched
    iterable classes, list(iterable) for anything else."""
    if (lister := _MATERIALIZERS.get(type(iterable))) is not None:
        return lister(iterable)
    return list(iterable)


def _fetch_all(self):
    """QuerySet._fetch_all() that materialises eligible reads natively.

    _fetch_all() turns the iterable into a list immediately, so the __iter__
    generator and its per-row stepping are pure overhead here: fetch_*() hands
    back the finished list instead. The iterable is still constructed the way
    this Django's stock _fetch_all() constructs it, so cursor semantics
    (server-side chunked reads on versions that use them) are unchanged.
    """
    if MODE.depth:
        return STOCK_FETCH_ALL(self)
    if self._result_cache is None:
        if _FETCH_ALL_CHUNKED:
            iterable = self._iterable_class(self, chunked_fetch=True)
        else:
            iterable = self._iterable_class(self)
        self._result_cache = _materialize(iterable)
    if self._prefetch_related_lookups and not self._prefetch_done:
        self._prefetch_related_objects()


_MATERIALIZERS = {
    ModelIterable: _model_list,
    MintModelIterable: _model_list,
    ValuesIterable: lambda it: _values_list(it, ValuesKind.DICT, ValuesIterable),
    MintValuesIterable: lambda it: _values_list(it, ValuesKind.DICT, ValuesIterable),
    ValuesListIterable: lambda it: _values_list(it, ValuesKind.TUPLE, ValuesListIterable),
    MintValuesListIterable: lambda it: _values_list(it, ValuesKind.TUPLE, ValuesListIterable),
    FlatValuesListIterable: lambda it: _values_list(it, ValuesKind.FLAT, FlatValuesListIterable),
    MintFlatValuesListIterable: lambda it: _values_list(
        it, ValuesKind.FLAT, FlatValuesListIterable
    ),
}
