"""Django configuration shared by the test suites (no pytest-django).

In-memory SQLite by default, or Postgres when DJ_MINT_TEST_DB is
"postgres:NAME" (host from DJ_MINT_TEST_HOST, default the /tmp socket; user
postgres; password from DJ_MINT_TEST_PASSWORD).
"""

import os

import django
from django.conf import settings


def _database():
    db = os.environ.get("DJ_MINT_TEST_DB", "")
    if not db.startswith("postgres:"):
        return {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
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
        if list(settings.INSTALLED_APPS) != list(installed_apps):
            raise RuntimeError(
                "tests/unit and tests/bench need different Django settings; "
                "run them in separate pytest invocations"
            )
        return
    settings.configure(
        DATABASES={"default": _database()},
        INSTALLED_APPS=list(installed_apps),
        USE_TZ=True,
        SECRET_KEY="x",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()
