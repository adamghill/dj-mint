"""A filter value is captured when stock captures it: inside filter(), for the lookups whose
get_prep_lookup() builds a new object (In/Range lists, RelatedIn key values), and not before
compile time for those that keep the caller's object (JSONField). A lazy chain must read a
container the caller mutates after filter() exactly as stock does - it used to re-read the
caller's list at evaluation and return different rows."""

import pytest
from django.db.models import Q

from helpers import stock
from testapp.models import Author, Book

B = Book.objects


def _in_list(terminal):
    def run():
        ids = [1, 2]
        qs = B.filter(pages__in=ids)
        ids.append(3)
        ids[0] = 4
        return terminal(qs)

    return run


def _pks(qs):
    return sorted(qs.values_list("pk", flat=True))


CASES = {
    "in list": _in_list(_pks),
    "in list, models": _in_list(lambda qs: sorted(b.pk for b in qs)),
    "in list, count": _in_list(lambda qs: qs.count()),
    "in list, sliced count": _in_list(lambda qs: qs[:5].count()),
    "in list, exists": _in_list(lambda qs: qs.filter(pages=3).exists()),
    "in list, chained filter": _in_list(lambda qs: _pks(qs.filter(pages__gte=0))),
    # extra() is not a lazy op: the chain is rebuilt by replaying its ops through stock
    "in list, realized by replay": _in_list(lambda qs: _pks(qs.extra(select={"x": "1"}))),
}


def _range():
    bounds = [1, 2]
    qs = B.filter(pages__range=bounds)
    bounds[1] = 5
    return _pks(qs)


def _q_in():
    ids = [1, 2]
    qs = B.filter(Q(pages__in=ids) | Q(pages=7))
    ids.append(3)
    return _pks(qs)


def _set_in():
    ids = {1, 2}
    qs = B.filter(pages__in=ids)
    ids.add(3)
    return _pks(qs)


def _str_in():
    titles = ["t1", "t2"]
    qs = B.filter(title__in=titles)
    titles[0] = "t3"
    return _pks(qs)


def _json_dict():
    # JSONField keeps the caller's dict and serializes it at compile time: stock sees the change.
    # Flat at filter() time (a copy would be exact-looking), completed afterwards: only a
    # recorder that copies when stock does not would miss the row.
    doc = {"z": 1}
    qs = B.filter(doc=doc)
    doc |= {"a": [1.5, None], "bb": "x"}  # now equal to the fixture's first book
    return _pks(qs)


def _instances_in():
    # RelatedIn normalizes instances to key values inside filter(): a later pk change is invisible
    # to stock. A shallow copy cannot freeze an instance, so this goes to stock.
    first, second = Author.objects.order_by("pk")[:2]
    qs = B.filter(author__in=[first])
    first.pk = second.pk
    return _pks(qs)


CASES |= {
    "range list": _range,
    "Q in list": _q_in,
    "in set": _set_in,
    "in str list": _str_in,
    "json dict": _json_dict,
    "in model instances": _instances_in,
}


@pytest.mark.parametrize("name", CASES)
def test_mutating_a_filter_value_after_filter_matches_stock(data, name):
    run = CASES[name]
    with stock():
        expected = run()
    assert run() == expected, "cold"
    assert run() == expected, "warm"
