# Changelog

## Unreleased

## 0.2.0

- Speed up querysets of a project's own `QuerySet` class, django-auto-prefetch's included, as much
  as Django's own. A class that overrides a method such as `_clone()` or `filter()` still gets only
  the faster rows.
- Fix wrong rows on a queryset with its own `Query` class. With django-safedelete, soft-deleted rows
  could be returned. Such a queryset could run the SQL cached for the same filter on a plain one, with
  no error. It now runs Django's own SQL every time.
- Fix `_fetch_mode` being `None` on a queryset built by calling a filtered queryset's own class.

## 0.1.0

First release: faster Django ORM reads, with the same results, SQL and errors as stock Django.

- Add model instances built in Rust, including `select_related()`, `only()`, `defer()` and
  annotations.
- Add `values()` and `values_list()` rows built in Rust.
- Add reuse of compiled SQL between querysets with the same structure, `count()`, `exists()` and
  `aggregate()` included.
- Add `dj_mint.serialize()` and `dj_mint.to_json()`, which turn a queryset into dicts or JSON
  without building model instances.
- Add support for Python 3.11 to 3.15, Django 5.2, 6.0 and 6.1, PostgreSQL (psycopg 3) and SQLite.
