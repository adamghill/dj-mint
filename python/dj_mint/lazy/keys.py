"""Exact content keys for the values and expressions the lazy layer's memos are keyed on."""

import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.db.models import Field, Model
from django.db.models.expressions import Expression
from django.db.models.fields import related_lookups as django_related_lookups

from ..shape import BAD_DETAIL

_MISS: Any = object()  # sentinel; Any so narrowing on assignment does not pin `ent` to `object`


# Types whose equality implies identical db params (`==` and hash are exact).
_EQ_EXACT = frozenset({str, int, bool, bytes, type(None)})
# Types where `==`/hash conflate values that prepare differently (1.0 == Decimal("1.0") ==
# Decimal("1") would share one memo slot, as would 0.0 and -0.0), so key on repr() instead.
_REPR_EXACT = frozenset(
    {float, Decimal, UUID, datetime.date, datetime.datetime, datetime.time, datetime.timedelta}
)


def _param_vkey(value, lhs=None):
    """Exact content key for a spec value: (type, representation) so values that merely
    compare equal (1 / 1.0 / True / Decimal("1.0")) never share params. Raises TypeError for
    values it can't key exactly; the memo lookup treats that as "don't memoize".

    A model instance's params are the columns its relation points at, which `to_field` makes
    something other than the pk: only `lhs`, the leaf's column, says which. Without it (an
    instance inside an expression) an instance can't be keyed."""
    cls = type(value)
    if cls in _EQ_EXACT:
        return (cls, value)
    if cls in _REPR_EXACT:
        return (cls, repr(value))
    if isinstance(value, Model):
        if lhs is None:
            raise TypeError(f"cannot key {cls.__name__} without its lookup's column")
        try:
            columns = django_related_lookups.get_normalized_value(value, lhs)
        except (AttributeError, ValueError):  # not a relation, or unsaved: stock decides
            raise TypeError(f"cannot key {cls.__name__} exactly") from None
        return (cls, tuple([_param_vkey(v) for v in columns]))
    if cls in (list, tuple):
        if len(value) > 1:
            types = set(map(type, value))
            if len(types) == 1 and next(iter(types)) in _EQ_EXACT:
                # One exact type throughout (an `in` list of ints or strs): the items themselves
                # are an exact key, built at C speed. A 3-tuple, so it can't meet the itemwise form.
                return (cls, next(iter(types)), tuple(value))
        return (cls, tuple(_param_vkey(v, lhs) for v in value))
    raise TypeError(f"cannot key {cls.__name__} exactly")


_CTOR_IDENTITY = Expression.__dict__["identity"]


def _exact_expr_key(obj):
    """Exact structural key for an expression (or a piece of its `identity`).

    `Expression.__eq__`/`__hash__` go through `identity`, a tuple of constructor args, so
    `Value(1) == Value(1.0) == Value(True)` (and `Value(Decimal("1")) == Value(Decimal("1.0"))`):
    keying a memo on the expression object itself serves one literal's params for another's.
    Walk the identity and key every literal exactly instead. Raises TypeError for anything it
    can't key exactly (the memo then just skips)."""
    cls = type(obj)
    # The walk is the cost, and most nodes are the strings/ints/tuples of an identity: test
    # those first, before the isinstance/hasattr probes meant for expression objects.
    if cls in _EQ_EXACT:
        return (cls, obj)
    if cls is tuple or cls is list:
        return (cls, tuple([_exact_expr_key(o) for o in obj]))
    if isinstance(obj, type | Field):  # classes, and model fields (hashed by field identity)
        return obj
    # The class, not the instance: hasattr() on the instance would compute the `identity`
    # cached_property (an inspect.signature bind) just to answer the question.
    if hasattr(cls, "identity"):  # expressions, Q, When, ... - Django's constructor-args tuple
        # One expression is keyed several times per evaluation (ops signature, annotation
        # check, params memo), and the walk is the cost. Cache it on the object, stamped with
        # the object's id: copy.copy() (resolve_expression() makes copies and then edits them)
        # duplicates __dict__ but not the id, so a copy never inherits its source's key. Django
        # caches `identity` itself on the instance the same way.
        state = getattr(obj, "__dict__", None)
        cached = state.get("_dj_mint_key") if state is not None else None
        if cached is not None and cached[0] == id(obj):
            return cached[1]
        ctor = state.get("_constructor_args") if state is not None else None
        if cls.identity is _CTOR_IDENTITY and type(ctor) is tuple and len(ctor) == 2:
            # @deconstructible's record of the constructor call. Expression.identity is built
            # from exactly these args, plus the signature's defaults bound through inspect (~6us
            # per new expression): keying the args directly is at least as fine (Sum("x") and
            # Sum("x", distinct=False) merely get two memo slots) and several times cheaper.
            # Only for that identity: Lookup's is its live lhs/rhs, which prep and
            # process_rhs() change after construction.
            args, kwargs = ctor
            key = (
                cls,
                _exact_expr_key(tuple(args)),
                tuple([(k, _exact_expr_key(v)) for k, v in sorted(kwargs.items())]),
            )
        else:
            key = (cls, _exact_expr_key(obj.identity))
        if state is not None:
            state["_dj_mint_key"] = (id(obj), key)
        return key
    if isinstance(obj, tuple | list):  # namedtuple-ish subclasses
        return (cls, tuple([_exact_expr_key(o) for o in obj]))
    if hasattr(obj, "deconstruct") and not isinstance(obj, Model):
        path, args, kwargs = obj.deconstruct()  # F("x"), OrderBy-free leaf helpers
        return (path, _exact_expr_key(tuple(args)), _exact_expr_key(tuple(sorted(kwargs.items()))))
    return _param_vkey(obj)


def _expr_key(expr):
    """(type, identity) - Expression.identity is Django's constructor-args
    signature, so Trunc(kind)/Extract(tzinfo) variants don't collide.
    BAD_DETAIL when identity is missing or unhashable - such ops_sig keys
    simply aren't memoized."""
    try:
        return _exact_expr_key(expr)
    except (AttributeError, TypeError):
        return BAD_DETAIL
