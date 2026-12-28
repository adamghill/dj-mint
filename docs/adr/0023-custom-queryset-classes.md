# 0023. Custom QuerySet classes are recorded when they only add to Django's

Status: Accepted · 2026-12-27

## Context
The lazy layer ([0006](0006-lazy-querysets.md)) recorded only on `type(qs) is QuerySet`. A project's
own class, even an empty one, kept the Rust rows but lost the per-query gain: `get()` 1.2x instead
of 3.9x. Many projects have such a class. django-auto-prefetch gives one to every model, and a user
reported no speedup with it.

## Decision
- For a project's class `Q`, record on a generated `(Q, LazyQuerySet)` subclass. `Q`'s methods run
  first and `super()` reaches the lazy layer where it would reach `QuerySet`.
- Only if `Q` and its parents override nothing the lazy layer takes a shortcut past. New names are
  fine. So are `_fetch_all()`, `as_manager()` and the write methods (`lazy.queryset._OVERRIDABLE`), because
  the lazy layer calls or leaves those where stock does. `_clone()`, `filter()`, `__init__()` and
  every other override send the class to stock, as before.
- The verdict is kept on the class and rechecked by the size of the class dicts, so a method
  patched on later (`mock.patch.object`) is noticed.
- A fallback calls `QuerySet._fetch_all(realized)`, not `realized._fetch_all()`: the realized
  queryset is a `Q` too, and its override is what called us.

## Consequences
- `get()` on a django-auto-prefetch model: 1.4x → 4.1x on SQLite, 1.2x → 2.0x on Postgres.
- `type(qs) is Q` is False for a recorded chain, as `type(qs) is QuerySet` already was for Django's
  own. `isinstance()`, `qs.__class__`, `type(qs).__name__` and pickles are the project's class.
  `Q.__subclasses__()` lists the generated class.
- A chain that ends in stock (a write, `extra()`) now pays for recording and replay on these
  classes, as it does on Django's (~1.05x stock).
- `tests/unit/test_custom_querysets.py` and a fuzz sweep that mixes both kinds of class.

## Rejected
- Patching `QuerySet` itself and keeping the recorded ops on the instance, so `type(qs)` is exact
  (Python has no hook that changes what `type()` returns). Not prototyped. It would patch about 15
  more methods and properties (`query`, `_clone()`, `_fetch_all()`, `count()`, `iterator()`, ...)
  for every queryset in the process, including those dj-mint leaves to stock, so a bug there could
  break any query. An exact type check on a queryset should be rare, and `isinstance()` works.

## Deferred
- Overriding `_clone()` and `__init__()` to carry an attribute through the chain. The two go together:
  django-parler, django-polymorphic, django-simple-history, django-model-utils and wagtail all
  override both. A prototype that calls the project's `_clone()` once per recorded op, with
  `super()._clone()` returning a cheap lazy copy, matched stock on attributes, SQL and the number of
  `_clone()` calls. `get()` went from 1.3x to 3.0x (SQLite). Still open: a `_clone()` or `__init__()`
  that reads `.query` must continue on stock from that op.
- It wouldn't help most of those packages. All but django-parler also override `filter()`,
  `annotate()`, `select_related()` or similar, or set their own iterable class.
