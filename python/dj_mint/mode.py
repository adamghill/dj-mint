"""Stock mode: dj_mint serves reads only.

Anything that writes or locks rows runs stock Django, and so does every queryset Django builds
while doing it (`Model._do_update`'s `filter(pk=...)`, the deletion Collector's cascade reads, a
related manager's existing-row lookups): nothing that changes data depends on dj_mint. Writes
have little to gain (the database's commit work and Django's signals dominate) and a wrong write
damages stored data.

`install()` wraps Django's write entry points with `stock_mode_wrapper()`. Every patched read
entry point checks `MODE.depth` - a C-level thread-local read, not a Python frame - and hands
the call to stock while it is set.
"""

import functools
import threading


class _Mode(threading.local):
    depth = 0  # > 0 while this thread runs inside a write entry point


MODE = _Mode()


def stock_mode_wrapper(fn):
    """`fn` with stock mode on for the duration of the call (nested calls nest)."""
    if getattr(fn, "_dj_mint_stock_mode", False):
        return fn

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        MODE.depth += 1
        try:
            return fn(*args, **kwargs)
        finally:
            MODE.depth -= 1

    wrapper.__dict__.update(_dj_mint_stock_mode=True, _dj_mint_wrapped=fn)
    return wrapper


def unwrap(fn):
    """The function stock_mode_wrapper() wrapped, or `fn` itself."""
    return getattr(fn, "_dj_mint_wrapped", fn)


# Related managers are classes built per relation by these factories; their write methods run in
# stock mode. get_or_create()/update_or_create() are left alone, as on QuerySet: their lookup is
# a read, and the row they create or update is written through save_base(), which is wrapped.
RELATED_MANAGER_WRITES = ("add", "remove", "clear", "set", "create")


def wrap_manager_class(cls, wrap=True):
    """Put a related-manager class's write methods in stock mode (or, wrap=False, take them out)."""
    for name in RELATED_MANAGER_WRITES:
        method = cls.__dict__.get(name)
        if method is not None:
            setattr(cls, name, stock_mode_wrapper(method) if wrap else unwrap(method))


def cached_manager_classes():
    """Related-manager classes Django has already built and cached on a relation descriptor.

    Descriptors cache their class (`related_manager_cls`) on first use: one built before
    install() came from the unwrapped factory and must be wrapped where it sits."""
    from django.apps import apps

    seen = set()
    for model in apps.get_models(include_auto_created=True):
        for attr in vars(model).values():
            cls = getattr(attr, "__dict__", {}).get("related_manager_cls")
            if isinstance(cls, type) and cls not in seen:
                seen.add(cls)
                yield cls


def stock_mode_manager_factory(factory):
    """A related-manager factory whose classes run their write methods in stock mode."""
    if getattr(factory, "_dj_mint_stock_mode", False):
        return factory

    @functools.wraps(factory)
    def wrapper(*args, **kwargs):
        cls = factory(*args, **kwargs)
        wrap_manager_class(cls)
        return cls

    wrapper.__dict__.update(_dj_mint_stock_mode=True, _dj_mint_wrapped=factory)
    return wrapper
