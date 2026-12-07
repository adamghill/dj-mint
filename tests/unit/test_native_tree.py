"""Native hydrate_tree(): RAW rows + a select_related() spec -> instance trees."""

import pytest
from django.db.models.base import ModelState

from dj_mint._djmint import hydrate_tree
from helpers import AUTHOR, BOOK, attnames, proto, state
from testapp.models import Author, Book

OPS = [0] * 9  # BOOK + AUTHOR columns, no conversion


def node(model, cols, pk_pos=-1, children=(), local=(0, None), remote=(0, None), extras=()):
    """A hydrate_tree spec node covering all of model's concrete fields."""
    return (
        model,
        attnames(model),
        list(cols),
        pk_pos,
        tuple(children),
        local,
        remote,
        ModelState,
        proto(),
        list(extras),
    )


def book_author(pk_pos=0, **child):
    return node(Book, range(6), children=[node(Author, range(6, 9), pk_pos=pk_pos, **child)])


def test_null_related_pk_skips_child():
    calls = []
    local = (2, lambda target, value: calls.append(("local", target, value)))
    remote = (2, lambda target, value: calls.append(("remote", target, value)))
    rows = [BOOK + AUTHOR, BOOK[:-1] + (None, None, None, None)]
    with_author, orphan = hydrate_tree(book_author(local=local, remote=remote), rows, OPS, [])
    author = calls[0][2]
    assert state(author)[1] == {"id": 7, "name": "alice", "city": "nyc"}
    assert calls == [
        ("local", with_author, author),
        ("remote", author, with_author),
        ("local", orphan, None),  # child skipped; remote not called
    ]


def test_cache_and_setattr_setters():
    spec = book_author(local=(1, "author"), remote=(4, "back"))
    (book,) = hydrate_tree(spec, [BOOK + AUTHOR], OPS, [])
    author = book._state.fields_cache["author"]
    assert book.author is author
    assert book.back is author  # setattr(value=book, name, target=author)


def test_extras_converted_and_set_via_setattr():
    spec = node(Book, range(6), extras=[("n", 6)])
    (book,) = hydrate_tree(spec, [BOOK + (21,)], [0] * 6 + [3], [lambda v: v * 2])
    assert book.n == 42
    assert "n" in book.__dict__


def test_helper_mutating_list_row():
    row = list(BOOK + AUTHOR)

    def clear(v):
        row.clear()
        return v

    (book,) = hydrate_tree(book_author(local=(1, "author")), [row], [3] + OPS[1:], [clear])
    assert book._state.fields_cache["author"].name == "alice"


# Malformed fields are TypeErrors naming the field, a missing field is an
# IndexError, and bad column/pk indexes are ValueErrors.
@pytest.mark.parametrize(
    "spec, exc",
    [
        (book_author(local=(9, None)), TypeError),
        (book_author(local=(1, 5)), TypeError),
        (node(Book, range(6))[:-1], IndexError),
        (node(Book, range(6), extras=[("n", 9)]), ValueError),
        (node(Book, [0, 1, 2, 3, 4, 9]), ValueError),
        (node(Book, range(5)), ValueError),
        (book_author(pk_pos=-1), ValueError),
        (book_author(pk_pos=3), ValueError),
        ((Book, ["a"], [9], -1, (), (0, None), (0, None), object, {}, []), ValueError),
    ],
    ids=[
        "unknown_setter_kind",
        "setter_name_not_str",
        "missing_extras",
        "extras_col_out_of_range",
        "col_out_of_range",
        "attnames_cols_mismatch",
        "child_pk_pos_negative",
        "child_pk_pos_past_end",
        "single_col_out_of_range",
    ],
)
def test_bad_specs_raise(spec, exc):
    with pytest.raises(exc):
        hydrate_tree(spec, [], OPS, [])


def test_shape_errors_name_the_field():
    with pytest.raises(TypeError, match=r"RawModelNode\.children") as excinfo:
        hydrate_tree(book_author(local=(9, None)), [], OPS, [])
    cause = excinfo.value
    while cause.__cause__ is not None:
        cause = cause.__cause__
    assert isinstance(cause, ValueError)
    assert "unknown setter kind 9" in str(cause)
