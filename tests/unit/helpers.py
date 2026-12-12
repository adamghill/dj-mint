"""Shared helpers for the unit tests (conftest.py has configured Django by now)."""

from contextlib import contextmanager

import dj_mint
from dj_mint.hydration import state_proto


@contextmanager
def stock():
    dj_mint.uninstall()
    try:
        yield
    finally:
        dj_mint.install()


def state(obj):
    """Comparable snapshot of an instance: __dict__ + _state + fields_cache tree."""
    d = {k: v for k, v in obj.__dict__.items() if k != "_state"}
    st = obj._state
    cache = {
        k: (state(v) if v is not None and hasattr(v, "_state") else v)
        for k, v in st.__dict__.get("fields_cache", {}).items()
    }
    # fields_cache: absent and empty compare equal (an accepted difference, AGENTS.md).
    return (type(obj), d, st.adding, st.db, cache, *fetch_state(st))


def fetch_state(st):
    """Django 6.1 fetch modes: the mode's type and the peer group (pks in row order)."""
    mode = type(st.__dict__["fetch_mode"]).__name__ if "fetch_mode" in st.__dict__ else None
    peers = st.__dict__.get("peers")
    if peers is not None:
        peers = [None if (p := ref()) is None else p.pk for ref in peers]
    return mode, peers


def tree(obj, depth=2):
    """Like state() but follows reverse caches too (bounded, they're cyclic)."""
    if obj is None or depth == 0:
        return obj is None
    d = {k: v for k, v in obj.__dict__.items() if k != "_state"}
    cache = {k: tree(v, depth - 1) for k, v in obj._state.__dict__.get("fields_cache", {}).items()}
    return (type(obj).__name__, d, obj._state.adding, obj._state.db, cache)


def outcome(fn):
    try:
        r = fn()
        return sorted(r) if isinstance(r, dict) else r
    except Exception as e:
        return type(e)


def assert_same_as_stock(make_qs, snapshot=state):
    with stock():
        expected = [snapshot(o) for o in make_qs()]
    got = [snapshot(o) for o in make_qs()]
    assert got == expected
    return got


# --- native module (src/lib.rs) ----------------------------------------------


def attnames(model):
    return [f.attname for f in model._meta.concrete_fields]


def proto():
    return state_proto("default")


# Book row: id, title, pages, doc, flag, author_id; then Author: id, name, city.
BOOK = (1, "t", 10, {"a": 1}, True, 7)
AUTHOR = (7, "alice", "nyc")
