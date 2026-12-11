"""dj_mint correctness tests.

Runs against a real app (tests/testapp) with dj_mint installed globally, on
in-memory SQLite by default or Postgres (see testapp/settings.py):

    pytest tests/unit
    DJ_MINT_TEST_DB=postgres:benchdb pytest tests/unit

Fast-path results are compared against stock Django (dj_mint uninstalled)
rather than against hand-written expectations.
"""

import pytest

from testapp.settings import configure

configure(["dj_mint", "testapp"])

from django.db import connection

from testapp.models import Attachment, Author, Book, CustomInit, Profile, Tag

MODELS = (Tag, Author, Book, Profile, Attachment, CustomInit)


@pytest.fixture(scope="session", autouse=True)
def data():
    with connection.schema_editor() as ed:
        for m in MODELS:
            ed.create_model(m)
    a1 = Author.objects.create(name="alice", city="nyc")
    a2 = Author.objects.create(name="bob")
    t1 = Tag.objects.create(label="django")
    t2 = Tag.objects.create(label="orm")
    a1.tags.add(t1, t2)
    a2.tags.add(t2)
    Profile.objects.create(author=a1, bio="hello")
    Book.objects.bulk_create(
        [
            Book(title=f"t{i}", pages=i, doc={"z": i, "a": [1.5, None], "bb": "x"}, author=a1)
            for i in range(150)
        ]
        + [Book(title="orphan", pages=0, doc=None, flag=False)]
    )
    Attachment.objects.create(title="f", file="x/a.txt")
    CustomInit.objects.create(a=1)
    yield
    with connection.schema_editor() as ed:
        for m in reversed(MODELS):
            ed.delete_model(m)


@pytest.fixture(autouse=True)
def clear_shape_cache():
    """The compiled-SQL shape cache is global; each test starts empty so a
    hit from an earlier test can't mask a compile it's asserting on."""
    from dj_mint.compiler import _SHAPE_CACHE

    _SHAPE_CACHE.clear()
    yield
    _SHAPE_CACHE.clear()
