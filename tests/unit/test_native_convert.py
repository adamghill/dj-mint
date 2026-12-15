"""Native convert_rows() and the per-column op plan it shares with the tree builders.

ops: 0 = pass through, 2 = int -> bool, >=3 = helpers[op - 3](value),
<0 = native JSON with helpers[-op - 1] as the fallback.
"""

import pytest
from django.db import connection
from django.db.models import JSONField

from dj_mint._djmint import convert_rows


class Boom(Exception):
    pass


def boom(*_):
    raise Boom


def fail(v):
    raise AssertionError(f"helper should not have been called (got {v!r})")


def convert1(ops, helpers, *values):
    """Run each value through a one-column scalar plan."""
    return convert_rows(2, [], [(v,) for v in values], ops, helpers)


JSON_CASES = [
    '{"b": 1, "aa": 2, "a": 3}',
    '{"x": 1, "x": 2, "y": 3}',
    "123456789012345678901234567890",
    "-0",
    "-0.0",
    "0.1",
    "2.2250738585072011e-308",
    "9007199254740993.0",
    "1e400",
    "NaN",
    "Infinity",
    "-Infinity",
    "not json",
    "",
    '"\\ud800"',
    '"\\u00e9"',
    "[" * 200 + "]" * 200,
    '{"nested": {"k": [1, {"z": true, "a": false}]}}',
    # serde_json's arbitrary_precision reads a one-entry object with this key as a number: an
    # object that really has it must stay an object (native parsing bails, Django's converter runs).
    '{"$serde_json::private::Number": "12"}',
    '{"$serde_json::private::Number": "1.5"}',
    '[{"$serde_json::private::Number": "7"}]',
    '{"a": {"$serde_json::private::Number": "1"}}',
    '{"\\u0024serde_json::private::Number": "12"}',
    '{"\\u0024serde_json::\\u0070rivate::Number": "12"}',
    '{"\\u0041": 1}',  # printable-ASCII escapes: json.dumps never writes them
    '"\\u007e"',
    '"\\u001f"',  # control characters: json.dumps does escape these
    # trailing data, whitespace
    "1 2",
    "{} x",
    ' {"a": 1} ',
    "\n[1]\n",
    # floats at the edges (correctly rounded, like float())
    "0.30000000000000004",
    "1.7976931348623157e308",
    "1.7976931348623159e308",
    "4.9e-324",
    "2.4703282292062327e-324",
    "1e-400",
    "-1e-400",
    "123.456e-7",
    "1E5",
    "-1e-0",
    "1.0",
    "100000000000000000000.0",
    "-9223372036854775808",
    "-9223372036854775809",
    "9223372036854775807",
    "18446744073709551616",
    # strings, containers
    '"\u00e9\u4e2d\U0001f600"',
    '"tab\\tnew\\nline\\"q\\""',
    "{}",
    "[]",
    '{"": [], "k": {}}',
    '[1, 2.5, "x", null, true, false, [], {}]',
    '{"x": 1, "y": 2, "x": 3}',
    "[" * 128 + "]" * 128,
    "[" * 127 + "]" * 127,
]


@pytest.mark.parametrize("raw", JSON_CASES, ids=[c[:30] for c in JSON_CASES])
def test_json_matches_jsonfield_from_db_value(raw):
    conv = JSONField().from_db_value
    expected = conv(raw, None, connection)
    (got,) = convert1([-1], [lambda v: conv(v, None, connection)], raw)
    assert repr(got) == repr(expected)
    if isinstance(expected, dict):
        assert list(got) == list(expected)  # key order


BOOL_VALUES = [True, False, 1, 0, 1.0, 0.0, 2, -1, 2**70, -(2**70), 0.5, "1", b"0", None]


@pytest.mark.parametrize("v", BOOL_VALUES, ids=repr)
def test_bool_op_matches_convert_booleanfield_value(v):
    expected = bool(v) if v in (0, 1) else v
    (got,) = convert1([2], [], v)
    # bools are singletons; everything else must be the same object
    assert got is (expected if isinstance(expected, bool) else v)


def test_call_op():
    assert convert_rows(1, [], [(1, "a")], [3, 4], [lambda v: v + 1, str.upper]) == [(2, "A")]


def test_converters_helper_applies_in_order_with_expression_and_connection():
    seen = []

    def conv(tag):
        def c(value, expression, connection):
            seen.append((tag, value, expression, connection))
            return f"{value}{tag}"

        return c

    helper = ([conv("a"), conv("b")], "expr", "conn")
    assert convert1([3], [helper], "x") == ["xab"]
    assert seen == [("a", "x", "expr", "conn"), ("b", "xa", "expr", "conn")]


def test_converters_helper_as_json_fallback():
    helper = ([lambda v, e, c: ("fallback", v)], None, None)
    assert convert1([-1], [helper], '{"a": 1}', "NaN") == [{"a": 1}, ("fallback", "NaN")]


def test_converters_helper_exception_propagates():
    with pytest.raises(Boom):
        convert1([3], [([boom], None, None)], 1)


@pytest.mark.parametrize(
    "helper, exc",
    [
        (([fail], None), ValueError),
        (([fail], None, None, None), ValueError),
        ((fail, None, None), TypeError),
    ],
    ids=["too_short", "too_long", "converters_not_a_sequence"],
)
def test_malformed_converters_helper_rejected_before_rows(helper, exc):
    with pytest.raises(exc):
        convert_rows(1, [], [], [3], [helper])


def test_helper_exception_propagates():
    with pytest.raises(Boom):
        convert_rows(1, [], [(1,)], [3], [boom])


def test_json_op_native_paths_skip_fallback():
    assert convert1([-1], [fail], b'{"a": [1, 2.5]}', '"x"', None) == [{"a": [1, 2.5]}, "x", None]
    # What json.dumps writes stays native: non-ASCII and control escapes, big ints, nesting.
    native = ['"\\u00e9\\u0001"', "123456789012345678901234567890", '{"a": {"b": [1e400]}}']
    assert convert1([-1], [fail], *native) == [
        "\u00e9\u0001",
        123456789012345678901234567890,
        {"a": {"b": [float("inf")]}},
    ]


@pytest.mark.parametrize(
    "raw",
    [
        '{"$serde_json::private::Number": "12"}',
        '{"\\u0024serde_json::private::Number": "12"}',
        '{"\\u0041": 1}',
    ],
)
def test_json_number_token_goes_to_django(raw):
    """An object that has serde's private number key, or could spell it with escapes, is parsed by
    Django's converter: natively it would come back as a number."""
    seen = []
    assert convert1([-1], [lambda v: seen.append(v) or "django"], raw) == ["django"]
    assert seen == [raw]


def test_json_op_fallback():
    seen = []
    fallback = [lambda v: seen.append(v) or "fallback"]
    transformed = {"already": "decoded"}  # e.g. a KeyTransform value
    assert convert1([-1], fallback, transformed, "not json", "NaN", 5) == ["fallback"] * 4
    assert seen == [transformed, "not json", "NaN", 5]
    with pytest.raises(Boom):
        convert1([-1], [boom], "{")


@pytest.mark.parametrize(
    "kind, keys, ops, expected",
    [
        (0, ["a", "b"], [0, 3], [{"a": 1, "b": 20}]),
        (1, [], [0, 3], [(1, 20)]),
        (2, [], [3, 0], [10]),
    ],
    ids=["dict", "tuple", "scalar"],
)
def test_kinds_with_list_rows(kind, keys, ops, expected):
    assert convert_rows(kind, keys, [[1, 2]], ops, [lambda v: v * 10]) == expected


def test_tuple_kind_passes_trailing_columns_through():
    assert convert_rows(1, [], [(1, 2, 3)], [3], [lambda v: -v]) == [(-1, 2, 3)]


def test_helper_mutating_list_row():
    row = [1, 2, 3]

    def clear(v):
        row.clear()
        return v

    assert convert_rows(1, [], [row], [3, 0, 0], [clear]) == [(1, 2, 3)]
    assert row == []


@pytest.mark.parametrize(
    "ops, helpers",
    [([3], []), ([4], [fail]), ([-2], [fail]), ([1], []), ([0, 2, 99], [])],
    ids=["call_no_helpers", "call_past_end", "json_past_end", "unknown_op_1", "unknown_op_99"],
)
def test_plan_validated_before_rows(ops, helpers):
    # rows=[] proves these fail at parse time, not when a cell is converted
    with pytest.raises(ValueError, match=r"^(unknown op|op -?\d+ refers to a missing helper)"):
        convert_rows(1, [], [], ops, helpers)


def test_unknown_kind_raises():
    with pytest.raises(ValueError, match="unknown kind 9"):
        convert_rows(9, [], [], [0], [])


@pytest.mark.parametrize(
    "kind, keys, rows, ops, exc",
    [
        (1, [], [(1,)], [0, 0], ValueError),
        (1, [], [(1,)], [0, 0, 0], ValueError),
        (0, ["a", "b"], [(1, 2)], [0], ValueError),
        (1, [], [5], [0], TypeError),
        (0, [1], [(1,)], [0], TypeError),
    ],
    ids=["row_short", "row_much_shorter", "more_keys_than_ops", "row_not_sequence", "key_not_str"],
)
def test_row_and_key_validation(kind, keys, rows, ops, exc):
    with pytest.raises(exc):
        convert_rows(kind, keys, rows, ops, [])


def test_bool_op_matches_django_for_other_numerics():
    """convert_booleanfield_value is `bool(v) if v in (0, 1) else v`: Decimal(1) == 1 counts."""
    from decimal import Decimal

    values = [0, 1, 2, True, 1.0, 0.0, 1.5, Decimal(1), Decimal(0), Decimal("1.5"), None, "1", b"1"]
    expected = [bool(v) if v in (0, 1) else v for v in values]
    got = convert1([2], [], *values)
    assert got == expected
    assert [type(x) for x in got] == [type(x) for x in expected]
