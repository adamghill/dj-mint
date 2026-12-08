"""Building instances from already-converted rows."""

from functools import cache

from django.db.models.base import ModelState

from ._djmint import hydrate as hydrate_rust


def hydrate_py(model, attnames, rows, state_cls, state_proto):
    """Pure-Python twin of the Rust function; isolates how much of the win is loop placement vs Rust itself."""
    new = object.__new__
    state_new = object.__new__
    out = []
    append = out.append
    for r in rows:
        obj = new(model)
        d = obj.__dict__
        d.update(zip(attnames, r, strict=False))
        st = state_new(state_cls)
        st.__dict__.update(state_proto)
        d["_state"] = st
        append(obj)
    return out


def _build_state_proto(db, fetch_mode):
    state = ModelState()
    state.adding = False
    state.db = db
    if fetch_mode is not None:
        state.fetch_mode = fetch_mode
    return dict(state.__dict__)


_cached_state_proto = cache(_build_state_proto)


def state_proto(db, fetch_mode=None):
    """The __dict__ every fetched instance's _state starts from (shared; don't mutate)."""
    try:
        return _cached_state_proto(db, fetch_mode)
    except TypeError:  # unhashable fetch_mode
        return _build_state_proto(db, fetch_mode)


def hydrate_rows(model, rows, db="default", attnames=None, fetch_mode=None, impl=hydrate_rust):
    """Hydrate already-fetched, already-converted rows (list of tuples) into instances."""
    attnames = attnames or [f.attname for f in model._meta.concrete_fields]
    return impl(model, list(attnames), rows, ModelState, state_proto(db, fetch_mode))
