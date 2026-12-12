"""Django configuration shared by the test suites (no pytest-django).

In-memory SQLite by default, or Postgres when DJ_MINT_TEST_DB is
"postgres:NAME" (host from DJ_MINT_TEST_HOST, default the /tmp socket; user
postgres; password from DJ_MINT_TEST_PASSWORD).
"""

import os

import django
from django.conf import settings


def is_postgres():
    return os.environ.get("DJ_MINT_TEST_DB", "").startswith("postgres:")


def _sqlite(name):
    # Shared-cache in-memory: every thread's connection sees the same database (a plain
    # ":memory:" gives each connection - and so each worker thread - its own empty one).
    return {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": f"file:djmint_{name}?mode=memory&cache=shared",
    }


def _database():
    db = os.environ.get("DJ_MINT_TEST_DB", "")
    if not db.startswith("postgres:"):
        return _sqlite("default")
    database = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": db.split(":", 1)[1],
        "USER": "postgres",
        "HOST": os.environ.get("DJ_MINT_TEST_HOST", "/tmp"),
    }
    if pw := os.environ.get("DJ_MINT_TEST_PASSWORD"):
        database["PASSWORD"] = pw
    return database


def configure(installed_apps):
    """Configure Django and run django.setup(), once per process.

    tests/unit installs dj_mint globally via INSTALLED_APPS while tests/bench
    patches it per test, so the two suites can't share a process.
    """
    if settings.configured:
        if [a for a in settings.INSTALLED_APPS if a != "django.contrib.postgres"] != list(
            installed_apps
        ):
            raise RuntimeError(
                "tests/unit and tests/bench need different Django settings; "
                "run them in separate pytest invocations"
            )
        return
    settings.configure(
        # "other" is always in-memory SQLite: a second alias (same vendor as default on SQLite
        # runs, a *different* vendor on Postgres runs) for multi-db / router tests.
        DATABASES={"default": _database(), "other": _sqlite("other")},
        INSTALLED_APPS=[*installed_apps, *(["django.contrib.postgres"] if is_postgres() else [])],
        USE_TZ=True,
        SECRET_KEY="x",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()


def drop_leftover_tables(connection):
    """Drop testapp tables a previous run left behind. The suites drop their own tables when they
    finish, but a killed run never gets there, and every later run would fail on CREATE TABLE.
    Only Postgres keeps anything between processes."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        names = [
            connection.ops.quote_name(name)
            for name in connection.introspection.table_names(cursor)
            if name.startswith("testapp_")
        ]
        if names:
            cursor.execute(f"DROP TABLE {', '.join(names)} CASCADE")
