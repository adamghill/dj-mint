"""Per-column conversion plan for the native module.

Each result column maps to an int op:

    PASS (0)       pass the driver value through
    BOOL (2)       int -> bool, natively
    call_op(i)     call helpers[i](value), which runs the real Django converter(s)
    json_op(i)     parse JSON natively, falling back to helpers[i] for anything
                   serde can't represent exactly (NaN, invalid JSON, lone
                   surrogates, non-str values), so output always equals
                   JSONField.from_db_value
"""

from typing import Any, NamedTuple

from django.db.models import JSONField

PASS = 0
BOOL = 2


def call_op(helper_index):
    return helper_index + 3


def json_op(helper_index):
    return -(helper_index + 1)


class ConversionPlan(NamedTuple):
    ops: list[int]
    helpers: list[Any]


def _is_stock_json_converter(conv):
    """The column's only converter is JSONField.from_db_value with the default decoder."""
    return (
        getattr(conv, "__func__", None) is JSONField.from_db_value and conv.__self__.decoder is None
    )


def _is_stock_bool_converter(conv):
    """A Django backend's DatabaseOperations.convert_booleanfield_value, i.e.
    `bool(value) if value in (0, 1) else value`."""
    func = getattr(conv, "__func__", None)
    return (
        func is not None
        and func.__name__ == "convert_booleanfield_value"
        and func.__module__.startswith("django.db.backends.")
    )


def _apply_all(convs, expression, connection):
    """One helper that runs a column's converters in order, like apply_converters()."""

    def apply(value):
        for c in convs:
            value = c(value, expression, connection)
        return value

    return apply


def conversion_plan(compiler):
    """The ConversionPlan for compiler's columns, or None if it can't reproduce
    apply_converters() exactly."""
    ncols = compiler.col_count
    fields = [s[0] for s in compiler.select[0:ncols]]
    if compiler.has_composite_fields(fields):
        return None
    ops = [PASS] * ncols
    helpers = []
    for pos, (convs, expression) in compiler.get_converters(fields).items():
        if pos >= ncols:
            return None
        if len(convs) == 1 and _is_stock_bool_converter(convs[0]):
            ops[pos] = BOOL
            continue
        helpers.append(_apply_all(tuple(convs), expression, compiler.connection))
        is_json = len(convs) == 1 and _is_stock_json_converter(convs[0])
        ops[pos] = (json_op if is_json else call_op)(len(helpers) - 1)
    return ConversionPlan(ops, helpers)
