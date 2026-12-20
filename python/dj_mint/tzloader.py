"""Django 6.1's psycopg 3 `timestamptz` loader on Django 5.2 and 6.0 (docs/adr/0022).

Those versions' `BaseTzLoader` inherits from psycopg's pure-Python loader, so psycopg's C loader
never runs. 6.1 wraps whichever loader psycopg registered (django/django#36960); this does the
same, in place, so connections that are already open use it too.

Django's adapters module can't be imported without psycopg, so it is patched if it is loaded, or
else at the first connection.
"""

import sys

from django.db.backends.signals import connection_created

from .mode import MODE

_MODULE = "django.db.backends.postgresql.psycopg_any"
_UID = "dj_mint.tzloader"
# psycopg's C loaders: a project's replacement is user code, which stock doesn't call here
_C_MODULES = ("psycopg_binary._psycopg", "psycopg_c._psycopg")


def _patch():
    """Patch the loader if Django's adapters are loaded; whether there is nothing left to do."""
    module = sys.modules.get(_MODULE)
    if module is None:
        return False
    base = getattr(module, "BaseTzLoader", None)  # absent with psycopg2
    if base is None or hasattr(module, "orig_tz_loader_cls"):  # Django 6.1 has its own
        return True
    stock_load = base.__dict__["load"]
    # Only Django's own class: another library's patch is left alone
    if stock_load.__module__ != _MODULE or "__init__" in base.__dict__:
        return True

    from psycopg import adapters, pq
    from psycopg.adapt import Loader

    c_loader = adapters.get_loader(adapters.types["timestamptz"].oid, pq.Format.TEXT)
    if c_loader is None or c_loader.__module__ not in _C_MODULES:
        return True
    stock_init = base.__init__

    def __init__(self, oid, context=None):
        if MODE.depth:  # inside a write: stock's loader (ADR 0008)
            stock_init(self, oid, context)
            self.orig_loader = None
            return
        Loader.__init__(self, oid, context)
        self.orig_loader = c_loader(oid, context)

    def load(self, data):
        if self.orig_loader is None:
            return stock_load(self, data)
        try:
            return self.orig_loader.load(data).replace(tzinfo=self.timezone)
        except Exception:  # noqa: BLE001 - stock parses it again and raises its own error
            stock_init(self, self.oid, self.connection)
            return stock_load(self, data)

    load._dj_mint_stock = stock_load  # ty: ignore[missing-attribute]
    base.__init__ = __init__
    base.load = load
    return True


def _on_connection(sender, **kwargs):
    if _patch():
        connection_created.disconnect(dispatch_uid=_UID)


def install_tzloader():
    if not _patch():
        connection_created.connect(_on_connection, weak=False, dispatch_uid=_UID)


def uninstall_tzloader():
    connection_created.disconnect(dispatch_uid=_UID)
    base = getattr(sys.modules.get(_MODULE), "BaseTzLoader", None)
    if base is None:
        return
    stock_load = getattr(base.__dict__["load"], "_dj_mint_stock", None)
    if stock_load is not None:
        base.load = stock_load
        del base.__init__
