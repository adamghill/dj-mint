"""Native hydrate(): already-converted rows -> model instances."""

import pytest
from django.db.models.base import ModelState

from dj_mint._djmint import hydrate
from helpers import BOOK, attnames, proto, state
from testapp.models import Book, CustomInit


@pytest.mark.parametrize("row", [BOOK, list(BOOK)], ids=["tuple", "list"])
def test_matches_from_db(row):
    names = attnames(Book)
    (obj,) = hydrate(Book, names, [row], ModelState, proto())
    assert state(obj) == state(Book.from_db("default", names, BOOK))
    assert obj._state.adding is False  # attribute read, not just __dict__


def test_skips_init():
    (obj,) = hydrate(CustomInit, ["id", "a"], [(1, 2)], ModelState, proto())
    assert obj.a == 2
    assert not hasattr(obj, "custom")


def test_state_is_per_instance_copy():
    p = proto()
    a, b = hydrate(Book, attnames(Book), [BOOK, BOOK], ModelState, p)
    assert a._state is not b._state
    a._state.db = "other"
    assert b._state.db == "default"
    assert p["db"] == "default"


@pytest.mark.parametrize(
    "rows, exc",
    [
        ([BOOK[:-1]], ValueError),
        ([BOOK + (0,)], ValueError),
        ([5], TypeError),
        ([iter(BOOK)], TypeError),
    ],
    ids=["too_short", "too_long", "not_a_sequence", "not_tuple_or_list"],
)
def test_bad_rows_raise(rows, exc):
    with pytest.raises(exc):
        hydrate(Book, attnames(Book), rows, ModelState, proto())


def test_non_str_attname_raises():
    with pytest.raises(TypeError):
        hydrate(Book, [*attnames(Book)[:-1], 3], [BOOK], ModelState, proto())
