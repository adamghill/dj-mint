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

from ._djmint import convert_rows, hydrate_tree
from .compiler import setup_query_once
from .conversion import PASS, conversion_plan
from .eligibility import fetch_mode, ineligible_reason
from .exceptions import IneligibleError
from .hydration import hydrate_py, hydrate_rust, state_proto
from .specs import flat_spec, plain_root_columns, root_spec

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


def _abandon_executed(iterable, results, reason):
    """Abandon an already-executed fast path: close its cursor, then iterate the
    stock way (which re-runs the query)."""
    import dj_mint  # STRICT is a package-level switch users flip at runtime

    iterable.last_reason = f"post-execute fallback: {reason}"
    if dj_mint.STRICT:
        raise RuntimeError(f"dj_mint: {iterable.last_reason}")
    if (close := getattr(results, "close", None)) is not None:
        close()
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
        db = qs.db
        compiler = qs.query.get_compiler(using=db)
        spec = None
        if qs.query.select_related:
            # Fill select/klass_info before executing so we can validate every
            # related model without running the query twice.
            setup_query_once(compiler)
            try:
                spec = root_spec(compiler, qs, db)
            except IneligibleError as e:
                yield from _fall_back(self, str(e))
                return
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)

        # Iterate the result chunks the way results_iter() does - one element
        # per fetchmany() call - so cursor fetch timing (and server-side cursor
        # lifetime) matches stock Django exactly.
        fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
        converters = compiler.get_converters(fields)
        if spec is None:
            if (plain := plain_root_columns(compiler)) is None:
                yield from _abandon_executed(self, results, "unexpected select shape")
                return
            model, attnames = plain
            proto = state_proto(db, fetch_mode(qs))
        no_conversion = [PASS] * compiler.col_count
        for row_chunk in results:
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
        db = qs.db
        compiler = qs.query.get_compiler(using=db)
        spec = plan = None
        if qs.query.select_related or qs.query.annotation_select:
            # Fill select/klass_info up front so related models (and the
            # conversion plan) are validated before the query runs.
            setup_query_once(compiler)
            try:
                spec = root_spec(compiler, qs, db)
            except IneligibleError as e:
                yield from _fall_back(self, str(e))
                return
            if (plan := conversion_plan(compiler)) is None:
                yield from _fall_back(self, "conversion plan")
                return
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)
        if spec is None:
            plan = conversion_plan(compiler)
            spec = flat_spec(compiler, qs, db) if plan is not None else None
        if spec is None or plan is None:
            yield from _abandon_executed(self, results, "unexpected select shape")
            return
        for row_chunk in results:
            yield from hydrate_tree(spec, row_chunk, plan.ops, plan.helpers)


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
        compiler = qs.query.get_compiler(qs.db)
        setup_query_once(compiler)
        if (plan := conversion_plan(compiler)) is None:
            yield from stock_iter(self)
            return
        keys = _values_keys(qs.query) if kind is ValuesKind.DICT else []
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)
        for row_chunk in results:
            yield from convert_rows(kind, keys, row_chunk, plan.ops, plan.helpers)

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
