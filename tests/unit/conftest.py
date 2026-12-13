"""dj_mint correctness tests.

Runs against a real app (tests/testapp) with dj_mint installed globally, on
in-memory SQLite by default or Postgres (see testapp/settings.py):

    pytest tests/unit
    DJ_MINT_TEST_DB=postgres:benchdb pytest tests/unit

Fast-path results are compared against stock Django (dj_mint uninstalled)
rather than against hand-written expectations.
"""

import pytest

from testapp.settings import configure, drop_leftover_tables, is_postgres

configure(["dj_mint", "testapp"])

from django.db import connection

from testapp.models import (
    Attachment,
    Author,
    Book,
    CustomInit,
    Gadget,
    Place,
    Profile,
    Restaurant,
    SlugPage,
    Tag,
)

MODELS = (
    Tag,
    Author,
    Book,
    Profile,
    Attachment,
    CustomInit,
    Place,
    Restaurant,
    Gadget,
    SlugPage,
)
if is_postgres():
    from testapp.models import PgThing

    MODELS += (PgThing,)


@pytest.fixture(scope="session", autouse=True)
def data(django_db_blocker):
    # pytest-django blocks DB access unless it manages the database; we create our own tables.
    with django_db_blocker.unblock():
        yield from _populate()


def _populate():
    if is_postgres():
        with connection.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS hstore")
        # django.contrib.postgres registers the hstore adapters on `connection_created`, and only
        # if the extension already exists - and caches the OID lookup per alias. On a fresh
        # database the first connect found nothing, so drop that cache and reconnect.
        from django.contrib.postgres import signals

        signals.get_hstore_oids.cache_clear()
        connection.close()
    drop_leftover_tables(connection)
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
    hit from an earlier test can't mask a compile it's asserting on.

    Tests run with first-use admission: a query's first run fills the caches, so a test that
    runs a shape twice gets a fill and a hit. That is what the pinned bug tests and the fuzzer's
    sequences were built and mutation-checked against (under production's second-sight
    admission the fuzz module catches half as many planted memo bugs). Second-sight admission
    has its own coverage: test_admission.py, the second-sight fuzz sweep, test_retention.py."""
    from dj_mint.cache import SHAPE_CACHE, set_admission

    set_admission(second_sight=False)
    SHAPE_CACHE.clear()
    yield
    SHAPE_CACHE.clear()
    set_admission(second_sight=False)
