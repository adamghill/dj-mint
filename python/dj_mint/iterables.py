"""QuerySet iterables that hydrate (or convert) rows natively.

install() copies the Mint* __iter__ functions onto Django's own iterable
classes, so those functions must only rely on what every Django iterable
instance has; shared logic lives in module-level helpers, not methods.
"""

from enum import IntEnum

from django.db.models.base import ModelState
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    ValuesIterable,
    ValuesListIterable,
)

from ._djmint import convert_rows, fetch_convert, fetch_hydrate, hydrate_tree
from .compiler import compile_query, execute_compiled, execute_native
from .conversion import (
    PASS,
    _plans_generation,
    cached_plan,
    column_signature,
    conversion_plan,
    merged_plan,
)
from .eligibility import fetch_mode, ineligible_reason
from .exceptions import IneligibleError
from .hydration import hydrate_py, hydrate_rust, state_proto
from .specs import flat_query_plan, plain_root_columns, root_spec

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


class MintModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable that also skips Django's per-column converter loop.

    Raw driver rows go straight to Rust, which applies native conversions where
    implemented (JSON, int->bool) and calls the real Django converters otherwise.
    Difference vs HydrateOnlyModelIterable: isolates the converter layer's headroom.
    Handles select_related() via hydrate_tree.
    """

    def __iter__(self):
        qs = self.queryset
        if reason := ineligible_reason(qs, allow_select_related=True, allow_annotations=True):
            yield from _fall_back(self, reason)
            return
        self.last_reason = None
        db, query = qs.db, qs.query
        compiler = query.get_compiler(using=db)
        # Compile first: related models, annotations and the conversion plan
        # are validated against the compiled select before the query runs.
        if (compiled := compile_query(compiler)) is None:
            return
        if query.select_related:
            try:
                spec = root_spec(compiler, qs, db)
            except IneligibleError as e:
                yield from _fall_back(self, str(e))
                return
            if (plan := conversion_plan(compiler)) is None:
                yield from _fall_back(self, "conversion plan")
                return
        else:
            spec, plan = flat_query_plan(compiler, qs, db)
            if spec is None:
                yield from _fall_back(self, "unexpected select shape")
                return
            if plan is None:
                yield from _fall_back(self, "conversion plan")
                return
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            # Server-side chunked reads: keep the lazy per-chunk loop so cursor
            # lifetime and fetch timing match stock exactly.
            for row_chunk in execute_compiled(
                compiler, compiled, self.chunked_fetch, self.chunk_size
            ):
                yield from hydrate_tree(spec, row_chunk, plan.ops, plan.helpers)
        else:
            yield from fetch_hydrate(
                spec,
                plan.ops,
                plan.helpers,
                execute_native(compiler, compiled, self.chunk_size),
            )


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


def _values_iter(kind, stock_cls):
    """__iter__ for the raw-fetch values() iterables.

    Eligibility is just "the conversion plan can reproduce apply_converters()";
    there's no model to check. Anything else falls back to the stock iterable.
    """
    stock_iter = STOCK_ITER[stock_cls]

    def __iter__(self):
        qs = self.queryset
        query = qs.query
        compiler = query.get_compiler(qs.db)
        if (compiled := compile_query(compiler)) is None:
            return
        keys = _values_keys(query) if kind is ValuesKind.DICT else []
        # The key captures the column layout and output names; converters for
        # non-Col columns are still resolved per query by merged_plan().
        key = (
            kind,
            qs.model,
            tuple(keys),
            column_signature(compiler),
            _plans_generation,
        )
        base, others = cached_plan(compiler.connection, "_dj_mint_col_plans", key, compiler)
        if (plan := merged_plan(compiler, base, others)) is None:
            yield from stock_iter(self)
            return
        if self.chunked_fetch and compiler.connection.features.can_use_chunked_reads:
            for row_chunk in execute_compiled(
                compiler, compiled, self.chunked_fetch, self.chunk_size
            ):
                yield from convert_rows(kind, keys, row_chunk, plan.ops, plan.helpers)
        else:
            yield from fetch_convert(
                kind,
                keys,
                plan.ops,
                plan.helpers,
                execute_native(compiler, compiled, self.chunk_size),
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
