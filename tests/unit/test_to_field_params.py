"""A model instance as a lookup value is keyed by the columns its relation points at.

Gadget.ref is a foreign key to Gadget.slug (`to_field`), so `filter(ref=g)` sends `g.slug`. The
params memo used to key `g` by its pk: once the slug changed, the old slug's params were served.
"""

import datetime

import pytest
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.query import QuerySet

from dj_mint.lazy.keys import _param_vkey
from helpers import stock
from testapp.models import Gadget


@pytest.fixture(autouse=True)
def rollback():
    with transaction.atomic():
        yield
        transaction.set_rollback(True)


FIELDS = {
    "code": "00000000-0000-0000-0000-000000000001",
    "price": "1.00",
    "made": datetime.datetime(2020, 1, 2, tzinfo=datetime.UTC),
    "day": datetime.date(2020, 1, 2),
    "span": datetime.timedelta(seconds=1),
    "ratio": 1.0,
}


def _flag(g):
    return Case(When(Q(ref=g), then=Value(1)), default=Value(0), output_field=IntegerField())


QUERIES = {
    "filter": lambda g: Gadget.objects.filter(ref=g),
    "filter_ordered": lambda g: Gadget.objects.filter(ref=g).order_by("pk"),
    "exclude": lambda g: Gadget.objects.exclude(ref=g),
    "in": lambda g: Gadget.objects.filter(ref__in=[g]),
    "q_or": lambda g: Gadget.objects.filter(Q(ref=g) | Q(pk=-1)),
    "related_manager": lambda g: g.refs.all(),
    "annotated": lambda g: Gadget.objects.annotate(hit=_flag(g)).filter(hit=1),
    "annotated_count": lambda g: Gadget.objects.annotate(n=Count("refs", filter=Q(refs__ref=g))),
}
TERMINALS = {
    "list": lambda qs: sorted((o.pk, getattr(o, "n", None)) for o in qs),
    "values_list": lambda qs: sorted(qs.values_list("pk", flat=True)),
    "count": QuerySet.count,
    "exists": QuerySet.exists,
    "first": lambda qs: getattr(qs.first(), "pk", None),
}


@pytest.mark.parametrize("terminal", TERMINALS)
@pytest.mark.parametrize("query", QUERIES)
def test_changed_to_field_value(query, terminal):
    target = Gadget.objects.create(slug="old", **FIELDS)

    def run():
        return TERMINALS[terminal](QUERIES[query](target))

    for _ in range(4):  # past the second-sight admission: every memo is warm
        run()
    target.slug = "new"
    target.save()
    Gadget.objects.create(slug="child", ref=target, **FIELDS)
    with stock():
        expected = run()
    assert run() == expected


def test_two_instances_with_one_pk():
    """The same row loaded before and after a change, as two requests would see it."""
    target = Gadget.objects.create(slug="old", **FIELDS)
    stale = Gadget.objects.get(pk=target.pk)
    Gadget.objects.filter(pk=target.pk).update(slug="new")
    fresh = Gadget.objects.get(pk=target.pk)
    child = Gadget.objects.create(slug="child", ref=fresh, **FIELDS)
    for _ in range(4):
        assert list(Gadget.objects.filter(ref=stale)) == []
        assert list(Gadget.objects.filter(ref=fresh)) == [child]


def test_an_instance_needs_its_column():
    with pytest.raises(TypeError):
        _param_vkey(Gadget(pk=1, slug="a"))
