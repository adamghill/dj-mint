"""Native serialize_tree(): RAW rows + a spec -> nested dicts, no model instances."""

import pytest

from dj_mint._djmint import serialize_tree

SPEC = (["id", "title"], [0, 1], -1, (("author", (["id", "name"], [2, 3], 0, ())),))


def test_list_rows_and_null_child():
    rows = [[1, "t", 7, "alice"], (2, "u", None, None)]
    assert serialize_tree(SPEC, rows, [0, 0, 0, 0], []) == [
        {"id": 1, "title": "t", "author": {"id": 7, "name": "alice"}},
        {"id": 2, "title": "u", "author": None},
    ]


def test_helper_mutating_list_row():
    row = [1, "t", 7, "alice"]

    def clear(v):
        row.clear()
        return v

    (d,) = serialize_tree(SPEC, [row], [3, 0, 0, 0], [clear])
    assert d["author"] == {"id": 7, "name": "alice"}


@pytest.mark.parametrize(
    "spec, ops, exc",
    [
        ((["a", "b"], [0], -1, ()), [0], ValueError),
        (([1], [0], -1, ()), [0], TypeError),
        ((["a"], [7], -1, ()), [0, 0], ValueError),
        ((["a"], [0], -1, (("c", (["b"], [1], 5, ())),)), [0, 0], ValueError),
    ],
    ids=["keys_cols_mismatch", "key_not_str", "col_out_of_range", "child_pk_pos_out_of_range"],
)
def test_bad_specs_raise(spec, ops, exc):
    with pytest.raises(exc):
        serialize_tree(spec, [(1, 2)], ops, [])
