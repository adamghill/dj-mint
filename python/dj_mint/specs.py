"""Specs describing a compiled query's column layout to the native module.

The Python side walks klass_info["related_klass_infos"] the way
RelatedPopulator does; the native side reads the specs by position, so the
NamedTuple field order is part of the contract with src/lib.rs.
"""

from enum import IntEnum
from functools import cache, partial
from types import CodeType
from typing import Any, NamedTuple

from django.db.models.base import ModelState
from django.db.models.expressions import Col
from django.db.models.fields.mixins import FieldCacheMixin
from django.db.models.sql.compiler import SQLCompiler

from ._djmint import flat_key as _native_flat_key
from ._djmint import parse_spec
from .conversion import cached_plan, merged_plan, plans_generation
from .eligibility import concrete_attnames, fetch_mode, model_reason
from .exceptions import IneligibleError
from .hydration import state_proto


class SetterKind(IntEnum):
    NOOP = 0
    CACHE = 1  # target._state.fields_cache[name] = value
    CALL = 2  # payload(target, value)
    REMOTE_CACHE = 3  # if value: value._state.fields_cache[name] = target
    SETATTR = 4  # setattr(value, name, target)


class Setter(NamedTuple):
    kind: SetterKind
    payload: Any = None


NOOP_SETTER = Setter(SetterKind.NOOP)


class ModelSpec(NamedTuple):
    """One model in a hydrate_tree() layout."""

    model: type
    attnames: list[str]
    cols: list[int]  # absolute row indexes, parallel to attnames
    pk_pos: int  # index into cols of the pk used for the NULL check; -1 for the root
    children: tuple["ModelSpec", ...]
    local: Setter
    remote: Setter
    state_cls: type
    state_proto: dict
    extras: list[tuple[str, int]]  # (name, col) from annotation_col_map


class SerializeSpec(NamedTuple):
    """One dict in a serialize_tree() layout."""

    keys: list[str]
    cols: list[int]
    pk_pos: int
    children: tuple[tuple[str, "SerializeSpec"], ...]


def _is_noop_code(code):
    """`lambda x, y: None` / `def f(x, y): pass`: two args, touches no names, returns None."""
    return (
        code.co_argcount == 2
        and not code.co_names
        and not code.co_freevars
        and code.co_consts in ((None,), ())
    )


@cache
def _setter_codes():
    """(noop, local_setter, remote_setter) code objects of the closures defined inside
    SQLCompiler.get_related_selections().

    Setters are recognised by code-object identity, not by __qualname__ strings: a renamed or
    added closure in a future Django makes this return empty sets (every setter is then
    called as-is: slower but exact) instead of silently misclassifying something.
    """
    noop, local, remote = set(), set(), set()
    outer = SQLCompiler.get_related_selections.__code__
    for const in outer.co_consts:
        if not isinstance(const, CodeType):
            continue
        if const.co_name in ("local_setter_noop", "<lambda>") and _is_noop_code(const):
            noop.add(const)
        elif const.co_name == "local_setter":
            local.add(const)
        elif const.co_name == "remote_setter":
            remote.add(const)
    return frozenset(noop), frozenset(local), frozenset(remote)


def setter_spec(setter):
    """Map a RelatedPopulator setter to its native Setter.

    Filtered relations use `partial(local_setter, final_field)` (REMOTE_CACHE)
    and `partial(remote_setter, name)` (SETATTR); anything unrecognised is
    called as-is.
    """
    if getattr(setter, "__func__", None) is FieldCacheMixin.set_cached_value:
        return Setter(SetterKind.CACHE, setter.__self__.cache_name)
    noop, local, remote = _setter_codes()
    if getattr(setter, "__code__", None) in noop:
        return NOOP_SETTER
    if isinstance(setter, partial) and len(setter.args) == 1 and not setter.keywords:
        code = getattr(setter.func, "__code__", None)
        if code in local:
            return Setter(SetterKind.REMOTE_CACHE, setter.args[0].remote_field.cache_name)
        if code in remote:
            return Setter(SetterKind.SETATTR, setter.args[0])
    return Setter(SetterKind.CALL, setter)


# --- column layout -------------------------------------------------------------


def _root_columns(compiler):
    """(model, attnames, start, end) for the base model's columns."""
    klass_info = compiler.klass_info
    select_fields = klass_info["select_fields"]
    start, end = select_fields[0], select_fields[-1] + 1
    attnames = [s[0].target.attname for s in compiler.select[start:end]]
    return klass_info["model"], attnames, start, end


def _annotation_extras(compiler):
    """(name, col) pairs for selected annotations, or None if the map has a
    shape we don't understand. Mirrors ModelIterable's
    `setattr(obj, name, row[col])` loop."""
    annotations = compiler.annotation_col_map
    if not annotations:
        return []
    ncols = len(compiler.select)
    for col in annotations.values():
        if type(col) is not int or not 0 <= col < ncols:
            return None
    return list(annotations.items())


def _tree_shape_ok(compiler, model, attnames, start, end, related_infos, extras):
    """The select is the root's concrete fields first, then related models and
    annotations."""
    return (
        start == 0
        and extras is not None
        and (end == len(compiler.select) or bool(related_infos) or bool(extras))
        and concrete_attnames(model).issuperset(attnames)
    )


def _related_columns(klass_info, select):
    """(attnames, cols) for a related model, mirroring RelatedPopulator.__init__."""
    model = klass_info["model"]
    select_fields = klass_info.get("select_fields") or ()
    if not select_fields:
        raise IneligibleError(f"related model {model.__name__}: no select fields")
    if klass_info["from_parent"]:
        indexes = {select[i][0].target.attname: i for i in select_fields}
        attnames = [f.attname for f in model._meta.concrete_fields if f.attname in indexes]
        return attnames, [indexes[a] for a in attnames]
    cols = list(range(select_fields[0], select_fields[-1] + 1))
    return [select[i][0].target.attname for i in cols], cols


def _pk_position(model, attnames):
    try:
        return attnames.index(model._meta.pk_fields[0].attname)
    except ValueError:
        raise IneligibleError(f"related model {model.__name__}: pk not in select") from None


# --- hydrate_tree specs -----------------------------------------------------------
#
# Callers must already have checked ineligible_reason(qs), which covers the
# root model (klass_info["model"] is qs.model); related models are checked here.


def plain_root_columns(compiler):
    """(model, attnames) when the select is exactly the base model's concrete
    fields, else None."""
    model, attnames, start, end = _root_columns(compiler)
    if (
        start != 0
        or end != len(compiler.select)
        or not concrete_attnames(model).issuperset(attnames)
        or compiler.annotation_col_map
        or compiler.klass_info.get("related_klass_infos")
    ):
        return None
    return model, attnames


def root_spec(compiler, qs, db):
    """ModelSpec for the base model + select_related() tree.

    Raises RuntimeError when the select shape is one we don't understand (a bug
    or a case ineligible_reason() didn't cover), and IneligibleError when a
    related model must hydrate the stock way.
    """
    model, attnames, start, end = _root_columns(compiler)
    related_infos = compiler.klass_info.get("related_klass_infos") or ()
    extras = _annotation_extras(compiler)
    if not _tree_shape_ok(compiler, model, attnames, start, end, related_infos, extras):
        raise RuntimeError("dj_mint: unexpected select shape; please report with the queryset")
    mode = fetch_mode(qs)
    return ModelSpec(
        model=model,
        attnames=attnames,
        cols=list(range(start, end)),
        pk_pos=-1,
        children=tuple(_related_spec(k, compiler.select, db, mode) for k in related_infos),
        local=NOOP_SETTER,
        remote=NOOP_SETTER,
        state_cls=ModelState,
        state_proto=state_proto(db, mode),
        extras=extras,
    )


def flat_spec(compiler, qs, db):
    """Root-only ModelSpec when there's no select_related(), so conversion +
    hydration still share hydrate_tree's code path; None if the select has a
    shape we don't understand."""
    model, attnames, start, end = _root_columns(compiler)
    extras = _annotation_extras(compiler)
    if (
        start != 0
        or extras is None
        or end + len(extras) != len(compiler.select)
        or not concrete_attnames(model).issuperset(attnames)
        or compiler.klass_info.get("related_klass_infos")
    ):
        return None
    return ModelSpec(
        model=model,
        attnames=attnames,
        cols=list(range(start, end)),
        pk_pos=-1,
        children=(),
        local=NOOP_SETTER,
        remote=NOOP_SETTER,
        state_cls=ModelState,
        state_proto=state_proto(db, fetch_mode(qs)),
        extras=extras,
    )


# --- cached flat specs ------------------------------------------------------------
#
# For a query without select_related(), everything flat_spec() and the
# conversion plan need is determined by the column signature _flat_key()
# builds, so a repeated query shape skips re-validation and plan construction.

_MAX_FLAT = 256


def _flat_key(compiler, qs):
    """Cache key covering everything flat_spec() and the Col-column plan depend on."""
    return _native_flat_key(compiler, qs, Col, plans_generation())


def _related_sig(select_related):
    """Nested (field_name, children) tuple for the select_related() tree.

    The paths determine every relation field (and so the setters and related
    models) in klass_info, which is what root_spec() reads.
    """
    if isinstance(select_related, dict):
        return tuple(sorted((name, _related_sig(sub)) for name, sub in select_related.items()))
    return True  # select_related() with no args selects every relation


def _related_models(spec):
    """Every related model in a ModelSpec tree."""
    out = []
    stack = list(spec.children)
    while stack:
        node = stack.pop()
        out.append(node.model)
        stack.extend(node.children)
    return tuple(out)


def tree_query_plan(compiler, qs, db):
    """(spec, ConversionPlan) for a select_related() query, cached like
    flat_query_plan(). The key adds the related-field path tree, which
    determines klass_info's related models, columns and setters. Related
    models' per-query checks (init signals) still run on every hit."""
    connection = compiler.connection
    store = getattr(connection, "_dj_mint_tree_plans", None)
    if store is None or len(store) >= _MAX_FLAT:
        store = connection._dj_mint_tree_plans = {}
    key = (*_flat_key(compiler, qs), _related_sig(qs.query.select_related))
    entry = store.get(key)
    if entry is None:
        spec = root_spec(compiler, qs, db)  # raises IneligibleError
        base, others = cached_plan(connection, "_dj_mint_col_plans", key, compiler)
        store[key] = entry = (spec, None, base, others, _related_models(spec))
    spec, handle, base, others, related = entry
    for model in related:
        if reason := model_reason(model):
            raise IneligibleError(f"related model {model.__name__}: {reason}")
    plan = merged_plan(compiler, base, others)
    # The parsed spec costs ~1us per query; a ParsedModelSpec handle borrows
    # the pre-built tree instead. Built lazily so a once-failed plan doesn't
    # block it forever.
    if plan is not None and handle is None:
        handle = parse_spec(spec, len(plan.ops))
        store[key] = (spec, handle, base, others, related)
    return handle if handle is not None else spec, plan


def flat_query_plan(compiler, qs, db):
    """(spec, ConversionPlan) for a query without select_related().

    spec is a ParsedModelSpec handle once one has been built (the raw
    ModelSpec tuple otherwise; the native functions accept both). Either
    element is None when the column layout isn't one the fast path handles
    (callers then fall back). Entries are keyed by the exact layout, so
    different selects (defer/only, annotations) never share one.
    """
    connection = compiler.connection
    store = getattr(connection, "_dj_mint_flat_plans", None)
    if store is None or len(store) >= _MAX_FLAT:
        store = connection._dj_mint_flat_plans = {}
    key = _flat_key(compiler, qs)
    entry = store.get(key)
    if entry is None:
        spec = flat_spec(compiler, qs, db)
        base, others = (
            (None, ())
            if spec is None
            else cached_plan(connection, "_dj_mint_col_plans", key, compiler)
        )
        store[key] = entry = (spec, None, base, others)
    spec, handle, base, others = entry
    plan = merged_plan(compiler, base, others)
    if spec is not None and plan is not None and handle is None:
        handle = parse_spec(spec, len(plan.ops))
        store[key] = (spec, handle, base, others)
    return handle if handle is not None else spec, plan


def _related_spec(klass_info, select, db, mode):
    """ModelSpec for one related klass_info, recursively."""
    model = klass_info["model"]
    if reason := model_reason(model):  # includes composite pks
        raise IneligibleError(f"related model {model.__name__}: {reason}")
    attnames, cols = _related_columns(klass_info, select)
    return ModelSpec(
        model=model,
        attnames=attnames,
        cols=cols,
        pk_pos=_pk_position(model, attnames),
        children=tuple(
            _related_spec(k, select, db, mode) for k in klass_info.get("related_klass_infos", ())
        ),
        local=setter_spec(klass_info["local_setter"]),
        remote=setter_spec(klass_info["remote_setter"]),
        state_cls=ModelState,
        state_proto=state_proto(db, mode),
        extras=[],
    )


# --- serialize_tree specs ---------------------------------------------------------


def _child_key(klass_info):
    """The attribute the parent exposes the related object under: the
    FilteredRelation alias (remote SETATTR), else the local setter's
    cache_name (forward FK / reverse one-to-one), else field.name."""
    remote = setter_spec(klass_info["remote_setter"])
    if remote.kind is SetterKind.SETATTR:
        return remote.payload
    local = setter_spec(klass_info["local_setter"])
    if local.kind is SetterKind.CACHE:
        return local.payload
    return klass_info["field"].name


def _serialize_children(related_infos, select):
    return tuple((_child_key(k), _serialize_related_spec(k, select)) for k in related_infos)


def _serialize_related_spec(klass_info, select):
    model = klass_info["model"]
    if model._meta.is_composite_pk:
        raise IneligibleError(f"related model {model.__name__}: composite pk")
    attnames, cols = _related_columns(klass_info, select)
    return SerializeSpec(
        keys=attnames,
        cols=cols,
        pk_pos=_pk_position(model, attnames),
        children=_serialize_children(klass_info.get("related_klass_infos", ()), select),
    )


def serialize_root_spec(compiler):
    """SerializeSpec for the root model + select_related() tree.

    Output keys are field attnames, matching values() output; annotations
    follow as extra keys.
    """
    model, attnames, start, end = _root_columns(compiler)
    related_infos = compiler.klass_info.get("related_klass_infos") or ()
    extras = _annotation_extras(compiler)
    if (
        not _tree_shape_ok(compiler, model, attnames, start, end, related_infos, extras)
        or model._meta.is_composite_pk
    ):
        raise IneligibleError("unexpected select shape")
    return SerializeSpec(
        keys=[*attnames, *(name for name, _ in extras)],
        cols=[*range(start, end), *(col for _, col in extras)],
        pk_pos=-1,
        children=_serialize_children(related_infos, compiler.select),
    )
