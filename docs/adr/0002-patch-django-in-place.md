# 0002. Patch Django's classes in place from `install()`

Status: Accepted · 2026-12-06 · [`fd73a96`](https://github.com/adamghill/dj-mint/commit/fd73a96)

## Context
The fast path has to reach every queryset an app builds, including those from third-party
packages, the admin and Django itself, with no change to models or managers.

## Decision
`install()` (called from `AppConfig.ready()`) patches `ModelIterable`, `ValuesIterable` and
related classes, a few `QuerySet` methods and `SQLCompiler.execute_sql` **in place**.
`uninstall()` reverses it; a second `install()` never double-wraps.
- Class identity doesn't change, so `issubclass()` checks, third-party iterable subclasses and
  pickled querysets behave as before.
- Patched methods keep stock's `__name__`/`__doc__` (Manager builds methods with `@wraps`).
- Runtime switches: `DJ_MINT = {"ENABLED": False}` makes the app a no-op; `{"LAZY": False}`
  keeps hydration and the shape cache but drops the lazy layer ([0017](0017-stats-without-hit-counters.md)).

## Later fixes that shaped this
- Django caches each relation's manager class on its descriptor. One built before `install()`
  came from the unwrapped factory, so wrapping the factory alone missed it. `install()` also
  wraps the classes already cached (`mode.cached_manager_classes`) (#9).
- Django's own test suite installs dj-mint before setup has finished; `install()` must tolerate
  that order (#9).

## Consequences
- dj-mint depends on Django internals that change between releases; AGENTS.md lists the ones
  to re-audit, and the matrix runs Django 5.2 / 6.0 / 6.1.

## Alternatives considered
- A custom `QuerySet`/`Manager` that models opt into: misses querysets the app doesn't own.
- Swapping in subclasses: breaks class identity for anything that checks or pickles them.
