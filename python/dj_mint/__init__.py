"""
dj_mint - prototype fast path for Django's row -> model-instance step.

What it is: a QuerySet iterable (HydrateOnlyModelIterable) that lets Django do everything it normally does
(build the query, compile the SQL, run it on Django's own connection, apply Django's converters)
and only replaces the final step, ModelIterable's per-row `Model.from_db(...)`, with a Rust function
that allocates the instance and fills __dict__ and _state directly.

What it is NOT: a new connection layer, a new query compiler, or an async engine. Transactions,
pooling, routers, the test runner, middleware and every backend keep working because they are
untouched. The price is that the Rust step only sees what Django's driver already produced
(post-converter Python values), so it cannot speed up driver decoding or converters.

Safety: it only takes the fast path when it can prove the result is identical to from_db(); anything
else falls back to stock ModelIterable. See `ineligible_reason()`.

Usage:

    # global: every model, manager, values()/values_list() and prefetch
    INSTALLED_APPS = [..., "dj_mint"]

    # or manually, e.g. outside a project/app context:
    import dj_mint; dj_mint.install()

    # or opt in per queryset / per manager:
    qs = Book.objects.all();  qs._iterable_class = dj_mint.MintModelIterable
    class Book(models.Model):
        objects = dj_mint.MintQuerySet.as_manager()
"""

from functools import partial
from inspect import getattr_static
from weakref import WeakKeyDictionary

from django.db.models import JSONField, Model, QuerySet
from django.db.models.base import ModelState
from django.db.models.fields.files import FileDescriptor, ImageFileDescriptor
from django.db.models.fields.mixins import FieldCacheMixin
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

from ._djmint import convert_rows as convert_rows_rust
from ._djmint import hydrate as hydrate_rust
from ._djmint import hydrate_tree as hydrate_tree_rust
from ._djmint import serialize_tree as serialize_tree_rust

__all__ = [
    "HydrateOnlyModelIterable",
    "MintModelIterable",
    "MintValuesIterable",
    "MintValuesListIterable",
    "MintFlatValuesListIterable",
    "HydrateOnlyPyModelIterable",
    "MintQuerySet",
    "hydrate_rust",
    "hydrate_py",
    "hydrate_rows",
    "ineligible_reason",
    "install",
    "uninstall",
    "serialize",
    "to_json",
]


# The stock __iter__ implementations, captured at import time. Every fallback
# calls these explicitly (never super().__iter__()), so install() can patch the
# stock classes in place without the fallbacks recursing into the fast path.
_STOCK_ITER = {
    cls: cls.__dict__["__iter__"]
    for cls in (ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable)
}


def install():
    """Route Django's stock row iterables through dj_mint, globally.

    Patches ModelIterable/ValuesIterable/ValuesListIterable/
    FlatValuesListIterable.__iter__ in place instead of rebinding the module
    names, so class identity is unchanged: issubclass() checks in Django
    (in_bulk(), prefetch_related()) and third-party iterable subclasses keep
    working, and pickled querysets don't reference dj_mint. Querysets dj_mint
    can't prove safe fall back to the stock logic per iteration.

    Called automatically when dj_mint is in INSTALLED_APPS (see apps.py);
    idempotent. uninstall() restores the stock methods.
    """
    ModelIterable.__iter__ = MintModelIterable.__iter__  # ty: ignore[invalid-assignment]
    ValuesIterable.__iter__ = MintValuesIterable.__iter__
    ValuesListIterable.__iter__ = MintValuesListIterable.__iter__
    FlatValuesListIterable.__iter__ = MintFlatValuesListIterable.__iter__


def uninstall():
    for cls, it in _STOCK_ITER.items():
        cls.__iter__ = it


# Set to True (e.g. in test settings) to raise instead of silently re-running a
# query when a fast-path invariant fails *after* execute_sql(); those paths
# should be unreachable for querysets ineligible_reason() accepts.
STRICT = False


def _post_execute_fallback(iterable, results, why):
    """Abandon an already-executed fast path: close its cursor and re-run stock."""
    iterable.last_reason = f"post-execute fallback: {why}"
    if STRICT:
        raise RuntimeError(f"dj_mint: {iterable.last_reason}")
    close = getattr(results, "close", None)
    if close is not None:
        close()


def _fetch_mode(qs):
    """QuerySet fetch mode (Django 6.1+); None on older Django."""
    return getattr(qs, "_fetch_mode", None)


# Descriptors whose __set__ on a fresh instance is exactly a __dict__ write.
# (ImageFileDescriptor only does extra work when the attribute already had a
# value; dimension fields are handled by a post_init listener, which already
# forces the stock path.)
_ALLOWED_DESCRIPTORS = (
    DeferredAttribute,
    ForeignKeyDeferredAttribute,
    FileDescriptor,
    ImageFileDescriptor,
)
_STOCK_INIT = Model.__init__
_STOCK_FROM_DB = Model.from_db.__func__
# Weak so dynamically created models (isolate_apps, migrations) aren't leaked.
_model_cache = WeakKeyDictionary()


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


_state_proto_cache = {}


def _state_proto(db, fetch_mode):
    try:
        return _state_proto_cache[(db, fetch_mode)]
    except KeyError:
        proto = ModelState()
        proto.adding = False
        proto.db = db
        if fetch_mode is not None:
            proto.fetch_mode = fetch_mode
        _state_proto_cache[(db, fetch_mode)] = d = dict(proto.__dict__)
        return d
    except TypeError:  # unhashable fetch_mode
        proto = ModelState()
        proto.adding = False
        proto.db = db
        proto.fetch_mode = fetch_mode
        return dict(proto.__dict__)


def hydrate_rows(model, rows, db="default", attnames=None, fetch_mode=None, impl=hydrate_rust):
    """Hydrate already-fetched, already-converted rows (list of tuples) into instances."""
    attnames = attnames or [f.attname for f in model._meta.concrete_fields]
    return impl(model, list(attnames), rows, ModelState, _state_proto(db, fetch_mode))


def _model_reason(model):
    cached = _model_cache.get(model)
    if cached is not None:
        return cached or None
    reason = ""
    if model.__new__ is not object.__new__:
        reason = "custom __new__"
    elif model.__init__ is not _STOCK_INIT:
        reason = "custom __init__"
    elif getattr(model.from_db, "__func__", None) is not _STOCK_FROM_DB:
        reason = "custom from_db"
    elif model.__setattr__ is not object.__setattr__:
        reason = "custom __setattr__"
    else:
        for f in model._meta.concrete_fields:
            desc = getattr_static(model, f.attname, None)
            if desc is not None and type(desc) not in _ALLOWED_DESCRIPTORS:
                reason = f"custom descriptor on {f.attname}: {type(desc).__name__}"
                break
    _model_cache[model] = reason
    return reason or None


def ineligible_reason(qs, allow_select_related=False, allow_annotations=False):
    """Return why this queryset must use stock ModelIterable, or None if the fast path is safe."""
    model, q = qs.model, qs.query
    r = _model_reason(model)
    if r:
        return r
    # Signal listeners can be added at any time, so this one is never cached.
    if pre_init.has_listeners(model) or post_init.has_listeners(model):
        return "pre_init/post_init listeners"
    if getattr(_fetch_mode(qs), "track_peers", False):
        return "fetch mode tracks peers"
    if q.select_related and not allow_select_related:
        return "select_related"
    if q.annotation_select and not allow_annotations:
        return "annotations"
    if q.extra:
        return "extra()"
    if q.combinator:
        return "union/intersection/difference"
    if q.select or not q.default_cols:
        return "explicit select list"
    if qs._known_related_objects:
        return "known related objects"
    if model._meta.is_composite_pk:
        return "composite pk"
    return None


def _root_spec(compiler, qs, db):
    """hydrate_tree spec for the base model + select_related() tree.

    Raises RuntimeError when the select shape is one we don't understand (a bug
    or a case ineligible_reason didn't cover), and _Ineligible when a model in
    the tree must hydrate the stock way.
    """
    fetch_mode = _fetch_mode(qs)
    select, klass_info = compiler.select, compiler.klass_info
    model_cls = klass_info["model"]
    sf = klass_info["select_fields"]
    start, end = sf[0], sf[-1] + 1
    init_list = [f[0].target.attname for f in select[start:end]]
    expected = _concrete_attnames(model_cls)
    related_infos = klass_info.get("related_klass_infos")
    extras = _annotation_extras(compiler)
    if (
        start != 0
        or extras is None
        or (end != len(select) and not related_infos and not extras)
        or not set(init_list) <= expected
    ):
        raise RuntimeError("dj_mint: unexpected select shape; please report with the queryset")
    reason = _model_reason(model_cls)
    if reason:
        raise _Ineligible(f"{model_cls.__name__}: {reason}")
    if pre_init.has_listeners(model_cls) or post_init.has_listeners(model_cls):
        raise _Ineligible(f"{model_cls.__name__}: init signal listeners")
    children = tuple(_related_spec(k, select, db, fetch_mode) for k in related_infos or ())
    return (
        model_cls,
        init_list,
        list(range(start, end)),
        -1,
        children,
        (0, None),
        (0, None),
        ModelState,
        _state_proto(db, fetch_mode),
        extras,
    )


def _annotation_extras(compiler):
    """(name, col) pairs for selected annotations, or None if the map has a
    shape we don't understand. Mirrors ModelIterable's
    `setattr(obj, name, row[col])` loop."""
    ann = compiler.annotation_col_map
    if not ann:
        return []
    ncols = len(compiler.select)
    if any(type(p) is not int or p < 0 or p >= ncols for p in ann.values()):
        return None
    return list(ann.items())


class HydrateOnlyModelIterable(ModelIterable):
    """ModelIterable with the per-row from_db() replaced by a batched Rust call.

    Django's converters still run; hydration (including the select_related()
    tree) happens in Rust.
    """

    hydrate = staticmethod(hydrate_rust)
    last_reason = None  # set per iteration; handy in tests and benchmarks

    def __iter__(self):
        qs = self.queryset
        reason = ineligible_reason(qs, allow_select_related=True)
        self.last_reason = reason
        if reason:
            yield from _STOCK_ITER[ModelIterable](self)
            return

        db = qs.db
        compiler = qs.query.get_compiler(using=db)
        spec = None
        if qs.query.select_related:
            # Fill select/klass_info before executing so we can validate every
            # related model without running the query twice.
            compiler.setup_query()
            try:
                spec = _root_spec(compiler, qs, db)
            except _Ineligible as e:
                self.last_reason = str(e)
                yield from _STOCK_ITER[ModelIterable](self)
                return
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)

        # Iterate the result chunks the way results_iter() does - one element
        # per fetchmany() call - so cursor fetch timing (and server-side cursor
        # lifetime) matches stock Django exactly.
        select = compiler.select
        fields = [s[0] for s in select[0 : compiler.col_count]]
        converters = compiler.get_converters(fields)
        klass_info = compiler.klass_info
        model_cls = klass_info["model"]
        if spec is None:
            sf = klass_info["select_fields"]
            start, end = sf[0], sf[-1] + 1
            init_list = [f[0].target.attname for f in select[start:end]]
            expected = _concrete_attnames(model_cls)
            if (
                start != 0
                or end != len(select)
                or not set(init_list) <= expected
                or compiler.annotation_col_map
                or klass_info.get("related_klass_infos")
                or _model_reason(model_cls)
                or pre_init.has_listeners(model_cls)
                or post_init.has_listeners(model_cls)
            ):
                _post_execute_fallback(self, results, "unexpected select shape")
                yield from _STOCK_ITER[ModelIterable](self)
                return
        else:
            model_cls, init_list = spec[0], spec[1]
        proto = _state_proto(db, _fetch_mode(qs))
        hydrate = self.hydrate
        for row_chunk in results:
            rows = iter(row_chunk)
            if converters:
                rows = compiler.apply_converters(rows, converters)
            rows = list(rows)
            if spec is not None:
                yield from hydrate_tree_rust(spec, rows, [0] * compiler.col_count, [])
            else:
                yield from hydrate(model_cls, init_list, rows, ModelState, proto)


class HydrateOnlyPyModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable with the hydration loop in pure Python. Isolates how much of the win needs Rust."""

    hydrate = staticmethod(hydrate_py)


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


def _conversion_plan(compiler, ncols):
    """Map each result column to a Rust-side op:

    0 = pass through, 2 = int -> bool,
    >=3 = call helpers[op - 3](value), which runs the real Django converter(s),
    <0  = parse JSON natively, falling back to helpers[-op - 1] for anything
          serde can't represent exactly (NaN, invalid JSON, lone surrogates,
          non-str values), so output always equals JSONField.from_db_value.

    Returns None if the plan can't reproduce apply_converters() exactly.
    """
    fields = [s[0] for s in compiler.select[0 : compiler.col_count]]
    if compiler.col_count != ncols or compiler.has_composite_fields(fields):
        return None
    converters = compiler.get_converters(fields)
    ops = [0] * ncols
    helpers = []
    conn = compiler.connection
    for pos, (convs, expression) in converters.items():
        if pos >= ncols:
            return None
        if len(convs) == 1 and _is_stock_bool_converter(convs[0]):
            ops[pos] = 2
            continue

        def apply(value, convs=tuple(convs), expr=expression, conn=conn):
            for c in convs:
                value = c(value, expr, conn)
            return value

        helpers.append(apply)
        if len(convs) == 1 and _is_stock_json_converter(convs[0]):
            ops[pos] = -len(helpers)
        else:
            ops[pos] = len(helpers) + 2
    return ops, helpers


class _Ineligible(Exception):
    pass


_concrete_attnames_cache = WeakKeyDictionary()


def _concrete_attnames(model):
    """Set of concrete-field attnames, cached per model class (don't mutate)."""
    try:
        return _concrete_attnames_cache[model]
    except KeyError:
        s = {f.attname for f in model._meta.concrete_fields}
        _concrete_attnames_cache[model] = s
        return s


def _setter_spec(setter):
    """Map a RelatedPopulator setter to a Rust-side op.

    kind 0 = no-op; 1 = target._state.fields_cache[name] = value;
    kind 2 = call the Python callable;
    kind 3 = if value: value._state.fields_cache[name] = target (filtered
             relation's `partial(local_setter, final_field)`);
    kind 4 = setattr(value, name, target) (filtered relation's
             `partial(remote_setter, name)`).
    """
    if getattr(setter, "__func__", None) is FieldCacheMixin.set_cached_value:
        return (1, setter.__self__.cache_name)
    qualname = getattr(setter, "__qualname__", "")
    # local_setter_noop, and the non-unique remote_setter `lambda x, y: None`.
    if qualname in (_DJANGO_SETTER + "local_setter_noop", _DJANGO_SETTER + "<lambda>"):
        return (0, None)
    if isinstance(setter, partial) and len(setter.args) == 1 and not setter.keywords:
        qualname = getattr(setter.func, "__qualname__", "")
        if qualname == _DJANGO_SETTER + "local_setter":
            return (3, setter.args[0].remote_field.cache_name)
        if qualname == _DJANGO_SETTER + "remote_setter":
            return (4, setter.args[0])
    return (2, setter)


_DJANGO_SETTER = "SQLCompiler.get_related_selections.<locals>."


def _related_spec(ki, select, db, fetch_mode):
    """Mirror RelatedPopulator.__init__ for one klass_info, recursively."""
    model = ki["model"]
    reason = _model_reason(model)
    if reason:
        raise _Ineligible(f"related model {model.__name__}: {reason}")
    if model._meta.is_composite_pk:
        raise _Ineligible(f"related model {model.__name__}: composite pk")
    if pre_init.has_listeners(model) or post_init.has_listeners(model):
        raise _Ineligible(f"related model {model.__name__}: init signal listeners")
    select_fields = ki.get("select_fields") or ()
    if not select_fields:
        raise _Ineligible(f"related model {model.__name__}: no select fields")
    if ki["from_parent"]:
        attname_indexes = {select[idx][0].target.attname: idx for idx in select_fields}
        model_init = (f.attname for f in model._meta.concrete_fields)
        init_list = [a for a in model_init if a in attname_indexes]
        cols = [attname_indexes[a] for a in init_list]
    else:
        cols = list(range(select_fields[0], select_fields[-1] + 1))
        init_list = [f[0].target.attname for f in select[cols[0] : cols[-1] + 1]]
    try:
        pk_pos = init_list.index(model._meta.pk_fields[0].attname)
    except ValueError:
        raise _Ineligible(f"related model {model.__name__}: pk not in select") from None
    children = tuple(
        _related_spec(k, select, db, fetch_mode) for k in ki.get("related_klass_infos", ())
    )
    return (
        model,
        init_list,
        cols,
        pk_pos,
        children,
        _setter_spec(ki["local_setter"]),
        _setter_spec(ki["remote_setter"]),
        ModelState,
        _state_proto(db, fetch_mode),
        [],
    )


class MintModelIterable(HydrateOnlyModelIterable):
    """HydrateOnlyModelIterable that also skips Django's per-column converter loop.

    Raw driver rows go straight to Rust, which applies native conversions where
    implemented (JSON, int->bool) and calls the real Django converters otherwise.
    Difference vs HydrateOnlyModelIterable: isolates the converter layer's headroom.
    Handles select_related() via hydrate_tree.
    """

    def __iter__(self):
        qs = self.queryset
        reason = ineligible_reason(qs, allow_select_related=True, allow_annotations=True)
        self.last_reason = reason
        if reason:
            yield from _STOCK_ITER[ModelIterable](self)
            return

        db = qs.db
        compiler = qs.query.get_compiler(using=db)
        spec = None
        if qs.query.select_related or qs.query.annotation_select:
            # Fill select/klass_info up front so related models (and the
            # conversion plan) are validated before the query runs.
            compiler.setup_query()
            try:
                spec = _root_spec(compiler, qs, db)
            except _Ineligible as e:
                self.last_reason = str(e)
                yield from _STOCK_ITER[ModelIterable](self)
                return
            plan = _conversion_plan(compiler, compiler.col_count)
            if plan is None:
                self.last_reason = "conversion plan"
                yield from _STOCK_ITER[ModelIterable](self)
                return
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)
        if spec is None:
            plan = _conversion_plan(compiler, compiler.col_count)
            spec = _flat_spec(compiler, qs, db) if plan is not None else None
            if spec is None:
                _post_execute_fallback(self, results, "unexpected select shape")
                yield from _STOCK_ITER[ModelIterable](self)
                return
        ops, helpers = plan
        for row_chunk in results:
            yield from hydrate_tree_rust(spec, row_chunk, ops, helpers)


def _flat_spec(compiler, qs, db):
    """Root-only spec when there's no select_related(): still goes through
    hydrate_tree so conversion + hydration share one code path."""
    select, klass_info = compiler.select, compiler.klass_info
    model_cls = klass_info["model"]
    sf = klass_info["select_fields"]
    start, end = sf[0], sf[-1] + 1
    init_list = [f[0].target.attname for f in select[start:end]]
    expected = _concrete_attnames(model_cls)
    extras = _annotation_extras(compiler)
    if (
        start != 0
        or extras is None
        or end + len(extras) != len(select)
        or not set(init_list) <= expected
        or klass_info.get("related_klass_infos")
        or _model_reason(model_cls)
        or pre_init.has_listeners(model_cls)
        or post_init.has_listeners(model_cls)
    ):
        return None
    return (
        model_cls,
        init_list,
        list(range(start, end)),
        -1,
        (),
        (0, None),
        (0, None),
        ModelState,
        _state_proto(db, _fetch_mode(qs)),
        extras,
    )


def _ser_related_spec(ki, select):
    """Serialize spec for one related_klass_info: (out_keys, cols, pk_pos, children).

    The child's dict key is the relation name the parent exposes - the local
    setter's cache_name (kind 1) or the filtered-relation alias (kind 4) -
    falling back to field.name for no-op/callable setters.
    """
    model = ki["model"]
    if model._meta.is_composite_pk:
        raise _Ineligible(f"related model {model.__name__}: composite pk")
    select_fields = ki.get("select_fields") or ()
    if not select_fields:
        raise _Ineligible(f"related model {model.__name__}: no select fields")
    if ki["from_parent"]:
        attname_indexes = {select[idx][0].target.attname: idx for idx in select_fields}
        model_init = (f.attname for f in model._meta.concrete_fields)
        attnames = [a for a in model_init if a in attname_indexes]
        cols = [attname_indexes[a] for a in attnames]
    else:
        cols = list(range(select_fields[0], select_fields[-1] + 1))
        attnames = [f[0].target.attname for f in select[cols[0] : cols[-1] + 1]]
    try:
        pk_pos = attnames.index(model._meta.pk_fields[0].attname)
    except ValueError:
        raise _Ineligible(f"related model {model.__name__}: pk not in select") from None
    children = tuple(
        (_ser_child_name(k), _ser_related_spec(k, select))
        for k in ki.get("related_klass_infos", ())
    )
    return (list(attnames), cols, pk_pos, children)


def _ser_child_name(ki):
    """The attribute the parent exposes the related object under: the
    FilteredRelation alias (remote setter kind 4), else the local setter's
    cache_name (forward FK / reverse one-to-one), else field.name."""
    remote_kind, remote_payload = _setter_spec(ki["remote_setter"])
    if remote_kind == 4:
        return remote_payload
    local_kind, local_payload = _setter_spec(ki["local_setter"])
    if local_kind == 1:
        return local_payload
    return ki["field"].name


def _ser_root_spec(compiler):
    """Serialize spec for the root model + select_related() tree.

    Output keys are field attnames, matching values() output.
    """
    select, klass_info = compiler.select, compiler.klass_info
    model_cls = klass_info["model"]
    sf = klass_info["select_fields"]
    start, end = sf[0], sf[-1] + 1
    init_list = [f[0].target.attname for f in select[start:end]]
    expected = _concrete_attnames(model_cls)
    related_infos = klass_info.get("related_klass_infos")
    extras = _annotation_extras(compiler)
    if (
        start != 0
        or extras is None
        or (end != len(select) and not related_infos and not extras)
        or not set(init_list) <= expected
        or model_cls._meta.is_composite_pk
    ):
        raise _Ineligible("unexpected select shape")
    children = tuple(
        (_ser_child_name(k), _ser_related_spec(k, select)) for k in related_infos or ()
    )
    keys = list(init_list) + [name for name, _ in extras]
    cols = list(range(start, end)) + [col for _, col in extras]
    return (keys, cols, -1, children)


def serialize(qs, chunk_size=2000):
    """Queryset -> list of dicts, emitted in Rust straight from raw rows.

    select_related() relations become nested dicts keyed by the relation name.
    Eligibility rules are the model-free subset of MintModelIterable's (no
    instances are created, so __init__/from_db/descriptors don't matter) - the
    query shape still has to be the plain concrete-field select the spec
    understands; anything else raises _Ineligible. Callers wanting guaranteed
    fallback should compare ineligible_reason()/use the iterables instead.
    """
    db = qs.db
    compiler = qs.query.get_compiler(using=db)
    compiler.setup_query()
    spec = _ser_root_spec(compiler)
    plan = _conversion_plan(compiler, compiler.col_count)
    if plan is None:
        raise _Ineligible("conversion plan cannot reproduce apply_converters()")
    ops, helpers = plan
    results = compiler.execute_sql(chunk_size=chunk_size)
    for row_chunk in results:
        yield from serialize_tree_rust(spec, row_chunk, ops, helpers)


def to_json(qs, chunk_size=2000, *, encoder=None, **json_kw):
    """Queryset -> JSON string. serialize() + json.dumps(DjangoJSONEncoder).

    encoder: optional callable(list[dict]) -> str|bytes, for a faster codec
    without adding a dependency, e.g.
        dj_mint.to_json(qs, encoder=lambda r: orjson.dumps(r, default=str))
    orjson handles datetime/UUID natively and `default=str` covers Decimal
    the same way DjangoJSONEncoder does (~7x faster than json.dumps here).
    """
    rows = list(serialize(qs, chunk_size=chunk_size))
    if encoder is not None:
        return encoder(rows)
    import json

    from django.core.serializers.json import DjangoJSONEncoder

    cls = json_kw.pop("cls", DjangoJSONEncoder)
    return json.dumps(rows, cls=cls, **json_kw)


_MISSING = object()


def _dictify(obj, node):
    """Build a serialize()-shaped dict from a hydrated object, using the same
    spec the Rust emitter uses - so the fallback path can't change the output
    shape."""
    keys, _cols, _pk, children = node
    src = obj.__dict__
    out = {}
    for k in keys:
        v = src.get(k, _MISSING)
        out[k] = getattr(obj, k) if v is _MISSING else v
    cache = obj._state.fields_cache
    for name, child in children:
        rel = cache.get(name, _MISSING)
        if rel is _MISSING:
            try:
                rel = getattr(obj, name)
            except AttributeError:
                rel = None
        out[name] = _dictify(rel, child) if rel is not None else None
    return out


class MintQuerySet(QuerySet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._iterable_class = MintModelIterable

    def serialize(self):
        """Queryset -> dicts (see dj_mint.serialize). Fast path emits them in
        Rust from raw rows; when the conversion plan can't represent the query
        it falls back to dictifying hydrated objects with the same spec, so
        the output shape is identical either way. Shapes serialize can't
        express at all (annotations, combinators, ...) raise _Ineligible."""
        try:
            yield from serialize(self)
            return
        except _Ineligible:
            pass
        compiler = self.query.get_compiler(using=self.db)
        compiler.setup_query()
        spec = _ser_root_spec(compiler)  # raises _Ineligible if inexpressible
        for obj in self:
            yield _dictify(obj, spec)

    def values(self, *fields, **expressions):
        qs = super().values(*fields, **expressions)
        qs._iterable_class = MintValuesIterable
        return qs

    def values_list(self, *fields, flat=False, named=False):
        qs = super().values_list(*fields, flat=flat, named=named)
        if not named:
            qs._iterable_class = MintFlatValuesListIterable if flat else MintValuesListIterable
        return qs


def _values_iter(kind, stock):
    """__iter__ for the raw-fetch values() iterables (kind: 0 dict, 1 tuple,
    2 flat). Bound by closure, not attributes, so install() can assign it onto
    Django's own classes.

    Eligibility is just "the conversion plan can reproduce apply_converters()";
    there's no model to check. Anything else falls back to the stock iterable.
    """
    stock_iter = _STOCK_ITER[stock]

    def __iter__(self):
        qs = self.queryset
        compiler = qs.query.get_compiler(qs.db)
        compiler.setup_query()
        plan = _conversion_plan(compiler, compiler.col_count)
        if plan is None:
            yield from stock_iter(self)
            return
        ops, helpers = plan
        keys = _values_keys(qs.query) if kind == 0 else []
        results = compiler.execute_sql(chunked_fetch=self.chunked_fetch, chunk_size=self.chunk_size)
        for row_chunk in results:
            yield from convert_rows_rust(kind, keys, row_chunk, ops, helpers)

    return __iter__


def _values_keys(query):
    """ValuesIterable's dict keys, in select order."""
    if query.selected:
        return list(query.selected)
    return [*query.extra_select, *query.values_select, *query.annotation_select]


class MintValuesIterable(ValuesIterable):
    """values() dicts built in Rust from raw rows."""

    __iter__ = _values_iter(0, ValuesIterable)


class MintValuesListIterable(ValuesListIterable):
    """values_list() tuples built in Rust from raw rows."""

    __iter__ = _values_iter(1, ValuesListIterable)


class MintFlatValuesListIterable(FlatValuesListIterable):
    """values_list(flat=True) scalars converted in Rust from raw rows."""

    __iter__ = _values_iter(2, FlatValuesListIterable)
