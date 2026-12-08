"""Per-queryset / per-manager opt-in."""

from django.db.models import QuerySet

from .compiler import compile_query
from .exceptions import IneligibleError
from .iterables import (
    MintFlatValuesListIterable,
    MintModelIterable,
    MintValuesIterable,
    MintValuesListIterable,
    _fetch_all,
)
from .serialization import dictify, serialize
from .specs import serialize_root_spec


class MintQuerySet(QuerySet):
    """QuerySet whose rows, values() and values_list() go through dj_mint.

    Use it without install(): `objects = MintQuerySet.as_manager()`.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._iterable_class = MintModelIterable

    _fetch_all = _fetch_all  # the fast materialisation install() applies globally

    def serialize(self):
        """Queryset -> dicts (see dj_mint.serialize). Fast path emits them in
        Rust from raw rows; when the conversion plan can't represent the query
        it falls back to dictifying hydrated objects with the same spec, so
        the output shape is identical either way. Shapes serialize can't
        express at all (combinators, extra(), ...) raise IneligibleError."""
        try:
            yield from serialize(self)
            return
        except IneligibleError:
            pass
        compiler = self.query.get_compiler(using=self.db)
        if compile_query(compiler) is None:  # fills in compiler.select for the spec
            return
        spec = serialize_root_spec(compiler)  # raises IneligibleError if inexpressible
        for obj in self:
            yield dictify(obj, spec)

    def values(self, *fields, **expressions):
        qs = super().values(*fields, **expressions)
        qs._iterable_class = MintValuesIterable
        return qs

    def values_list(self, *fields, flat=False, named=False):
        qs = super().values_list(*fields, flat=flat, named=named)
        if not named:
            qs._iterable_class = MintFlatValuesListIterable if flat else MintValuesListIterable
        return qs
