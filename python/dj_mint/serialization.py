"""Queryset -> dicts / JSON without building model instances."""

import json

from django.core.serializers.json import DjangoJSONEncoder

from ._djmint import fetch_serialize
from .conversion import conversion_plan
from .exceptions import IneligibleError
from .execute import compile_query, execute_native
from .shape import shaped_compile
from .specs import serialize_root_spec


def serialize(qs, chunk_size=2000):
    """Queryset -> list of dicts, emitted in Rust straight from raw rows.

    select_related() relations become nested dicts keyed by the relation name.
    Eligibility rules are the model-free subset of MintModelIterable's (no
    instances are created, so __init__/from_db/descriptors don't matter) - the
    query shape still has to be the plain concrete-field select the spec
    understands; anything else raises IneligibleError. Callers wanting
    guaranteed fallback should use MintQuerySet.serialize() instead.
    """
    if (hit := shaped_compile(qs.query, qs.db)) is not None:
        compiler, compiled = hit
    else:
        compiler = qs.query.get_compiler(using=qs.db)
        compiled = compile_query(compiler)
    if compiled is None:
        return
    spec = serialize_root_spec(compiler)
    if (plan := conversion_plan(compiler)) is None:
        raise IneligibleError("conversion plan cannot reproduce apply_converters()")
    yield from fetch_serialize(
        spec,
        plan.native,
        plan.helpers,
        execute_native(compiler, compiled, False, chunk_size),
    )


def to_json(qs, chunk_size=2000, *, encoder=None, **json_kw):
    """Queryset -> JSON string. serialize() + json.dumps(DjangoJSONEncoder).

    encoder: optional callable(list[dict]) -> str|bytes, for a faster codec,
    e.g. `encoder=lambda r: orjson.dumps(r, default=str)`. It replaces
    DjangoJSONEncoder entirely (and `json_kw` is ignored), so the *output is not
    identical* for every type: DjangoJSONEncoder writes datetimes with millisecond
    precision (`...05.123Z`) and timedeltas as ISO 8601 durations (`P1DT00H00M00S`),
    whereas orjson writes microseconds (`+00:00` or `Z` per its options) and
    `default=str` renders timedeltas as `1 day, 0:00:00`. UUID and Decimal-as-str
    match. If byte-for-byte parity with DjangoJSONEncoder matters, don't pass `encoder`.
    """
    if encoder is not None and json_kw:
        raise TypeError("json.dumps() options are ignored when `encoder` is given")
    rows = list(serialize(qs, chunk_size=chunk_size))
    if encoder is not None:
        return encoder(rows)
    json_kw.setdefault("cls", DjangoJSONEncoder)
    return json.dumps(rows, **json_kw)


_MISSING = object()


def dictify(obj, spec):
    """Build a serialize()-shaped dict from a hydrated object, using the same
    spec the Rust emitter uses - so the fallback path can't change the output
    shape."""
    src = obj.__dict__
    out = {}
    for key in spec.keys:
        value = src.get(key, _MISSING)
        out[key] = getattr(obj, key) if value is _MISSING else value
    cache = obj._state.fields_cache
    for name, child in spec.children:
        related = cache.get(name, _MISSING)
        if related is _MISSING:
            related = getattr(obj, name, None)
        out[name] = None if related is None else dictify(related, child)
    return out
