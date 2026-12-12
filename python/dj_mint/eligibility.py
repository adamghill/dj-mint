"""When the fast path is provably identical to Model.from_db()."""

from inspect import getattr_static
from typing import NamedTuple

from django.db.models import Model
from django.db.models.fields.files import FileDescriptor, ImageFileDescriptor
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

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


class ModelInfo(NamedTuple):
    """Facts about a model class that dj_mint checks on every query."""

    class_reason: str | None  # why the class itself rules out the fast path
    concrete_attnames: frozenset[str]
    # The concrete_fields tuple this was derived from. Options caches it and drops it
    # on _expire_cache() (add_to_class(), apps.clear_cache(), ...), so an identity check
    # is enough to notice that the model's fields changed under us.
    fields: tuple


def model_info(model):
    """The model's ModelInfo, cached on its _meta (so it's freed with the class,
    e.g. for dynamically created models) and re-derived when its fields change."""
    meta = model._meta
    fields = meta.concrete_fields
    info = getattr(meta, "_dj_mint_info", None)
    if info is None or info.fields is not fields:
        info = meta._dj_mint_info = ModelInfo(
            _class_reason(model), frozenset(f.attname for f in fields), fields
        )
    return info


def concrete_attnames(model):
    """Concrete-field attnames of a model class."""
    return model_info(model).concrete_attnames


def _class_reason(model):
    """The part of model_reason() that only depends on the class itself."""
    if model.__new__ is not object.__new__:
        return "custom __new__"
    if model.__init__ is not _STOCK_INIT:
        return "custom __init__"
    if getattr(model.from_db, "__func__", None) is not _STOCK_FROM_DB:
        return "custom from_db"
    if model.__setattr__ is not object.__setattr__:
        return "custom __setattr__"
    if model._meta.is_composite_pk:
        return "composite pk"
    for f in model._meta.concrete_fields:
        desc = getattr_static(model, f.attname, None)
        if desc is not None and type(desc) not in _ALLOWED_DESCRIPTORS:
            return f"custom descriptor on {f.attname}: {type(desc).__name__}"
    return None


def model_reason(model):
    """Why instances of `model` must be built by from_db(), or None."""
    if reason := model_info(model).class_reason:
        return reason
    # Signal listeners can be added at any time, so this one is never cached.
    # Most projects connect no pre_init/post_init receivers at all, and an empty
    # receivers list is much cheaper to check than has_listeners().
    for signal in (pre_init, post_init):
        if signal.receivers and signal.has_listeners(model):
            return "pre_init/post_init listeners"
    return None


def fetch_mode(qs):
    """QuerySet fetch mode (Django 6.1+); None on older Django."""
    return getattr(qs, "_fetch_mode", None)


def ineligible_reason(
    qs,
    allow_select_related=False,
    allow_annotations=False,
    allow_known_related=False,
    allow_peers=False,
):
    """Return why this queryset must use stock ModelIterable, or None if the fast path is safe.

    allow_peers: the caller tracks FETCH_PEERS peers itself (iterables.track_peers) - only for
    the root model, so select_related() under FETCH_PEERS (one peer list per relation) still
    goes stock."""
    model, query = qs.model, qs.query
    if reason := model_reason(model):
        return reason
    if getattr(fetch_mode(qs), "track_peers", False) and (not allow_peers or query.select_related):
        return "fetch mode tracks peers"
    if query.select_related and not allow_select_related:
        return "select_related"
    if query.annotation_select and not allow_annotations:
        return "annotations"
    if query.extra:
        return "extra()"
    if query.combinator:
        return "union/intersection/difference"
    if query.select or not query.default_cols:
        return "explicit select list"
    if qs._known_related_objects and not allow_known_related:
        return "known related objects"
    return None
