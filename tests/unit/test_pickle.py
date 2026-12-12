"""Querysets must pickle and deepcopy at any point: dj_mint's per-Query compile cache holds a
live connection, so it must not travel with the Query."""

import copy
import pickle

import pytest

from testapp.models import Author, Book

MAKE = {
    "filter": lambda: Book.objects.filter(pages__lt=5).order_by("pk"),
    "only": lambda: Book.objects.only("title").order_by("pk"),
    "select_related": lambda: Book.objects.select_related("author").order_by("pk"),
    "distinct": lambda: Book.objects.filter(pages__lt=5).distinct().order_by("pk"),
    "prefetch": lambda: Author.objects.prefetch_related("books").order_by("pk"),
}


@pytest.mark.parametrize("how", [lambda q: pickle.loads(pickle.dumps(q)), copy.deepcopy])
@pytest.mark.parametrize("name", list(MAKE))
def test_evaluated_querysets_round_trip(name, how, data, django_assert_num_queries):
    for _ in range(2):  # the first evaluation of a shape takes a different path
        qs = MAKE[name]()
        expected = [o.pk for o in qs]
        clone = how(qs)
        if how is copy.deepcopy:  # Django's deepcopy drops the rows and queries again
            assert [o.pk for o in clone] == expected
        else:
            with django_assert_num_queries(0):
                assert [o.pk for o in clone] == expected
        assert [o.pk for o in clone.all()] == expected  # and it can still query


def test_iterator_compile_cache_does_not_travel(data):
    qs = Book.objects.extra(where=["1=1"]).order_by("pk")
    plain = Book.objects.order_by("pk")
    for q in (qs, plain):
        list(q.iterator())
        assert [o.pk for o in copy.deepcopy(q)] == [o.pk for o in q]
        pickle.dumps(q.query)
