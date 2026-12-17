# 0018. CI runs when a PR is ready for review, not on drafts

Status: Accepted · 2026-12-12 · [`00e8138`](https://github.com/adamghill/dj-mint/commit/00e8138) · Postgres speed gates in CI: Proposed

## Context
Each perf step was verified locally first (units on both databases, gates, `nox`, Django's suite,
fuzz). Running the full matrix on every push to a draft repeated that work.

## Decision
- Draft PRs skip CI. The full matrix runs when a PR is marked ready, on later pushes, and on
  `main`.
- Django's own suite runs by hand (`django-suite.yml`) and locally (`just test-django-suite`).

## Proposed
Run the speed gates on Postgres in CI too. Six `test_calls.py` gates once failed only on
Postgres, unnoticed because CI runs them on SQLite. They pass on Postgres today.
