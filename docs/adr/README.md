# Architecture decision records

An ADR records a choice between alternatives, or an idea that was rejected or deferred. Bug
fixes live in commit messages and PR descriptions; the rules they left behind live in
`AGENTS.md` (Invariants, Things that bit before) with the tests that guard them. Fixes that
shaped a decision are listed in that decision's ADR.

Statuses: **Accepted** (on `main`), **Prototype** (branch / draft PR), **Experimental**
(opt-in, being tested), **Proposed**, **Deferred**, **Rejected**.

The Status line links the commits, PRs and branches that carry the decision, e.g.
[`abc1234`](https://github.com/adamghill/dj-mint/commit/abc1234) ([#12](https://github.com/adamghill/dj-mint/pull/12)).
Link only what is pushed: a commit that was rebased gets its new hash.
A mention of another ADR links to its file, e.g. [0009](0009-second-sight-admission.md).

| # | Decision | Status |
|---|---|---|
| 0001 | [Keep Django's Query, compiler and connection; replace only the per-query and per-row work](0001-keep-djangos-query-and-connection.md) | Accepted |
| 0002 | [Patch Django's classes in place from `install()`](0002-patch-django-in-place.md) | Accepted |
| 0003 | [Rows are built in Rust; Python decides eligibility](0003-rust-hydration-python-decides.md) | Accepted |
| 0004 | [Cache Django's compiled SQL by query shape; verify params on fill](0004-shape-cache-sql-from-django.md) | Accepted |
| 0005 | [Cache keys are exact and contain everything that changes the SQL or params](0005-exact-keys.md) | Accepted |
| 0006 | [Lazy querysets: record ops instead of building a Query](0006-lazy-querysets.md) | Accepted |
| 0007 | [Code using dj-mint must not be able to tell; list the accepted differences](0007-code-must-not-be-able-to-tell.md) | Accepted |
| 0008 | [Writes are always stock](0008-writes-are-stock.md) | Accepted |
| 0009 | [Fill a shape on its second use](0009-second-sight-admission.md) | Accepted |
| 0010 | [Hand forms mint can never serve to stock as early as possible](0010-hand-unservable-forms-to-stock-early.md) | Accepted |
| 0011 | [Related managers on the fast path, mirroring stock per Django version](0011-related-managers-mirror-stock.md) | Accepted |
| 0012 | [Django 6.1 fetch modes: queryset state, served natively](0012-fetch-modes.md) | Accepted (native FETCH_PEERS + `select_related`: Deferred) |
| 0013 | [Annotated `count()`/`exists()` cached under the whole lazy shape](0013-annotated-count-exists.md) | Accepted (every `count()` to stock: Rejected) |
| 0014 | [Global caches are bounded and hold no request data](0014-caches-hold-no-request-data.md) | Accepted |
| 0015 | [Tests compare against stock; bugs are pinned and mutation-checked](0015-test-against-stock.md) | Accepted |
| 0016 | [Speed gates count Python calls, not time](0016-gate-call-counts-not-time.md) | Accepted |
| 0017 | [Runtime switches, and `stats()` without hit counters](0017-stats-without-hit-counters.md) | Accepted |
| 0018 | [CI runs when a PR is ready for review, not on drafts](0018-ci-runs-on-ready-prs.md) | Accepted (Postgres gates in CI: Proposed) |
| 0019 | [Benchmarks measure what an app runs, and show their noise](0019-benchmarks-measure-what-apps-run.md) | Accepted |
| 0020 | [Speedups rejected because they're observable, unsafe or worth nothing](0020-rejected-observable-speedups.md) | Rejected |
| 0021 | [`serialize()` returns dicts without building instances](0021-serialize-without-instances.md) | Accepted |
| 0022 | [Postgres datetimes: Django 6.1's `timestamptz` loader on 5.2 and 6.0](0022-backport-timestamptz-loader.md) | Accepted |
| 0023 | [Custom QuerySet classes are recorded when they only add to Django's](0023-custom-queryset-classes.md) | Accepted |
