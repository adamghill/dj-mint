# 0021. `serialize()` returns dicts without building instances, and doesn't validate

Status: Accepted · 2026-12-06 · [`fd73a96`](https://github.com/adamghill/dj-mint/commit/fd73a96)

## Context
API read paths often build model instances only to turn them into dicts.

## Decision
`dj_mint.serialize(qs)` returns dicts straight from the rows; `dj_mint.to_json(qs)` a JSON string
via `DjangoJSONEncoder` (or `encoder=`). It is for read paths where the database is the source
of truth: no validation, no prefetch results, no custom `__init__`/`from_db`/descriptors.
Select shapes it can't map (`extra()`) raise `IneligibleError` instead of guessing.

## Consequences
This is the one opt-in API; everything else works through `install()` ([0002](0002-patch-django-in-place.md)). Its output is not
"the same as stock" by design, since stock has no equivalent call.
