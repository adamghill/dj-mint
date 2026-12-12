"""Per-column conversion plan for the native module.

Each result column maps to an int op:

    PASS (0)       pass the driver value through
    BOOL (2)       int -> bool, natively
    call_op(i)     apply helpers[i], the real Django converter(s)
    json_op(i)     parse JSON natively, falling back to helpers[i] for anything
                   serde can't represent exactly (NaN, invalid JSON, lone
                   surrogates, non-str values), so output always equals
                   JSONField.from_db_value

A helper is `(converters, expression, connection)`: the native side calls
each converter as `value = converter(value, expression, connection)`, like
apply_converters(), with no Python wrapper frame per cell. (It also accepts a
plain one-argument callable.)
"""

from functools import cache
from typing import Any

from django.core.signals import setting_changed
from django.db.models import JSONField
from django.db.models.expressions import Col

from ._djmint import parse_plan

PASS = 0
BOOL = 2


def call_op(helper_index):
    return helper_index + 3


def json_op(helper_index):
    return -(helper_index + 1)


class ConversionPlan:
    """The per-column ops + helpers, plus a lazily parsed native handle.

    `native` is the same plan parsed once by the Rust module (`ParsedPlan`); the native entry
    points accept it in place of `ops`, so a cached plan is never re-parsed per fetch (nor per
    fetchmany chunk of a RowIter).
    """

    __slots__ = ("_native", "helpers", "ops")

    def __init__(self, ops: list[int], helpers: list[Any]):
        self.ops = ops
        self.helpers = helpers
        self._native = None

    @property
    def native(self):
        native = self._native
        if native is None:
            native = self._native = parse_plan(self.ops, self.helpers)
        return native

    def __repr__(self):
        return f"ConversionPlan(ops={self.ops!r}, helpers=<{len(self.helpers)}>)"


def _is_stock_json_converter(conv):
    """The column's only converter is JSONField.from_db_value with the default decoder."""
    return (
        getattr(conv, "__func__", None) is JSONField.from_db_value and conv.__self__.decoder is None
    )


def _is_stock_bool_converter(conv):
    """A Django backend's DatabaseOperations.convert_booleanfield_value, i.e.
    `bool(value) if value in (0, 1) else value`."""
    func = getattr(conv, "__func__", None)
    return func is not None and _is_stock_bool_func(func)


@cache
def _is_stock_bool_func(func):
    return func.__name__ == "convert_booleanfield_value" and func.__module__.startswith(
        "django.db.backends."
    )


def column_signature(compiler):
    """Per-column attnames for plain field cols, None for expressions."""
    return tuple(
        expr.target.attname if type(expr) is Col else None
        for expr, *_ in compiler.select[0 : compiler.col_count]
    )


def cached_plan(connection, attr, key, compiler):
    """(base plan, positions of non-Col columns) for `key`, cached per connection.

    The key must capture everything that determines the column layout other
    than the identity of non-Col expressions; their converters are resolved
    per query by merged_plan().
    """
    store = getattr(connection, attr, None)
    if store is None or len(store) >= _MAX_PLANS:
        store = {}
        setattr(connection, attr, store)
    entry = store.get(key)
    if entry is None:
        fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
        col_key, others = _plan_key(fields)
        base = _cached_column_plan(compiler, fields, col_key, others)
        entry = (base, others)
        store[key] = entry
    return entry


def merged_plan(compiler, base, others):
    """`base` with this query's converters for the non-Col positions merged in."""
    if base is None or not others:
        return base
    fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
    return _build_plan(compiler, fields, others, base)


def conversion_plan(compiler):
    """The ConversionPlan for compiler's columns, or None if it can't reproduce
    apply_converters() exactly."""
    fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
    key, others = _plan_key(fields)
    if len(others) == len(fields):
        return _build_plan(compiler, fields, others)
    base = _cached_column_plan(compiler, fields, key, others)
    if not others or base is None:
        return base
    # Annotations and other expressions: their converters depend on the
    # expression itself, so look those up per query on top of the cached part.
    return _build_plan(compiler, fields, others, base)


# The converters of a plain model-field column (Col) depend only on its
# target/output fields and the backend (Col.get_db_converters(),
# ops.get_db_converters()), so that part of a plan is cached per connection.
# Backends may consult settings when picking converters (e.g. MySQL and
# USE_TZ), so any setting change invalidates every cached plan.
_MAX_PLANS = 512
_plans_generation = 0


def plans_generation():
    """The current generation (bumped by any setting change). Always read it through this
    function: `from .conversion import _plans_generation` would copy the int at import time and
    never see an invalidation."""
    return _plans_generation


def _invalidate_plans(**kwargs):
    global _plans_generation
    _plans_generation += 1


setting_changed.connect(_invalidate_plans, dispatch_uid="dj_mint.conversion")


def _plan_key(fields):
    """(cache key for the Col columns, positions of every other column)."""
    key = [_plans_generation]
    others = []
    for pos, expr in enumerate(fields):
        if type(expr) is Col:
            key.append((expr.alias, id(expr.target), id(expr.output_field)))
        else:
            key.append(None)
            others.append(pos)
    return tuple(key), others


def _cached_column_plan(compiler, fields, key, others):
    """The plan for just the Col columns (other columns left as PASS)."""
    connection = compiler.connection
    plans = getattr(connection, "_dj_mint_plans", None)
    if plans is None or len(plans) >= _MAX_PLANS:
        plans = connection._dj_mint_plans = {}
    try:
        return plans[key][0]
    except KeyError:
        skip = set(others)
        plan = _build_plan(compiler, fields, [p for p in range(len(fields)) if p not in skip])
        # Keep the columns' fields alive while the entry exists, so the id()s in the key can't
        # be reused by other fields. Only the Col targets/output fields are the key's ids: not
        # the select expressions themselves, which for annotations can hold request literals.
        plans[key] = (plan, [(e.target, e.output_field) for e in fields if type(e) is Col])
        return plan


def _build_plan(compiler, fields, positions, base=None):
    """Add the converters of fields[p] for p in positions to `base` (or to an
    all-PASS plan)."""
    subset = [fields[p] for p in positions]
    if compiler.has_composite_fields(subset):
        return None
    ops = list(base.ops) if base else [PASS] * len(fields)
    helpers = list(base.helpers) if base else []
    connection = compiler.connection
    for i, (convs, expression) in compiler.get_converters(subset).items():
        pos = positions[i]
        if len(convs) == 1 and _is_stock_bool_converter(convs[0]):
            ops[pos] = BOOL
            continue
        helpers.append((convs, expression, connection))
        is_json = len(convs) == 1 and _is_stock_json_converter(convs[0])
        ops[pos] = (json_op if is_json else call_op)(len(helpers) - 1)
    return ConversionPlan(ops, helpers)
