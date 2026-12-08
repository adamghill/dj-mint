"""dj_mint.serialize() / to_json() / MintQuerySet.serialize()."""

import json

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, FilteredRelation, Q

import dj_mint
from helpers import stock
from testapp.models import Author, Book


def t1_relation(qs):
    return qs.annotate(t1=FilteredRelation("books", condition=Q(books__title="t1"))).select_related(
        "t1"
    )


def test_flat_matches_values():
    with stock():
        expected = list(Book.objects.values())
    assert list(dj_mint.serialize(Book.objects.all())) == expected


def test_nested():
    for d in dj_mint.serialize(Book.objects.select_related("author")):
        if d["author_id"] is None:
            assert d["author"] is None
        else:
            assert d["author"] == {"id": d["author_id"], "name": "alice", "city": "nyc"}


def test_reverse_one_to_one_key():
    rows = {r["name"]: r for r in dj_mint.serialize(Author.objects.select_related("profile"))}
    assert rows["alice"]["profile"]["bio"] == "hello"
    assert rows["bob"]["profile"] is None


def test_filtered_relation_keyed_by_alias():
    rows = list(dj_mint.serialize(t1_relation(Author.objects.order_by("pk"))))
    assert rows[0]["t1"]["title"] == "t1"
    assert rows[1]["t1"] is None
    assert "books" not in rows[0]


def test_deferred():
    rows = list(dj_mint.serialize(Book.objects.only("id", "title")))
    assert set(rows[0]) == {"id", "title"}


def test_annotations_as_keys():
    rows = list(dj_mint.serialize(Author.objects.annotate(n=Count("books")).order_by("pk")))
    assert rows[0]["n"] == 150
    assert rows[1]["n"] == 0
    assert list(rows[0]) == ["id", "name", "city", "n"]


def test_inexpressible_shape_raises_ineligible_error():
    qs = Book.objects.extra(select={"one": "1"})
    with pytest.raises(dj_mint.IneligibleError):
        list(dj_mint.serialize(qs))
    with pytest.raises(dj_mint.IneligibleError):
        list(dj_mint.MintQuerySet(model=Book).extra(select={"one": "1"}).serialize())


def test_to_json_matches_django_encoder():
    qs = Book.objects.select_related("author")[:10]
    rows = list(dj_mint.serialize(qs))
    assert dj_mint.to_json(qs) == json.dumps(rows, cls=DjangoJSONEncoder)


def test_to_json_custom_encoder():
    qs = Book.objects.all()[:5]
    captured = []
    out = dj_mint.to_json(
        qs, encoder=lambda r: captured.append(r) or b"len:" + str(len(r)).encode()
    )
    assert out == b"len:5"
    assert captured[0] == list(dj_mint.serialize(qs))  # encoder got the dicts


@pytest.mark.parametrize(
    "make",
    [lambda q: q.select_related("profile"), t1_relation],
    ids=["reverse_one_to_one", "filtered_relation"],
)
def test_mint_queryset_serialize_fallback_same_shape(make, monkeypatch):
    expected = list(dj_mint.serialize(make(Author.objects.order_by("pk"))))
    monkeypatch.setattr("dj_mint.serialization.conversion_plan", lambda compiler: None)
    rows = list(make(dj_mint.MintQuerySet(model=Author).order_by("pk")).serialize())
    assert rows == expected
