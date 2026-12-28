"""Per-form regression gate: mint must never do more Python work than stock for *any* common
query form - including the ones that fall back to stock.

`test_calls.py` pins the forms the fast path was built for. This file pins the rest, because a
fallback is where an innocent-looking change hurts: the lazy layer records ops, then has to
replay them onto a real Query, and a form that cannot be served lazily pays for both. Every form
below is measured steady-state (after the shape cache and memos are warm) as mint frames / stock
frames; the ceiling is the measured ratio plus headroom.

Ratios above 1.0 are real, known costs, each with a reason; they must not grow. Anything that
silently starts falling back shows up as its ratio jumping towards 1.
"""

import pytest
from django.db import transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Prefetch, Q, QuerySet, Subquery, Sum
from test_calls import steady_state_counts, under

from testapp.models import Author, Book

B, A = Book.objects, Author.objects


class CustomQuerySet(QuerySet):
    """A project's own class, wrapping _fetch_all() as django-auto-prefetch does."""

    def _fetch_all(self):
        super()._fetch_all()

    def short(self):
        return self.filter(pages__lt=3)


class CloneQuerySet(QuerySet):
    """Overrides a method the lazy layer skips, so every chain runs stock."""

    def _clone(self):
        return super()._clone()


def _for_update():
    with transaction.atomic():  # required on Postgres
        return list(B.select_for_update().filter(pages=1))


# name -> (callable, ceiling on mint_frames / stock_frames)
def _related_author():
    return A.order_by("pk").first()


FORMS = {
    "all": (lambda: list(B.filter(pk__lte=2)), 0.47),  # 0.30 sqlite / 0.40 pg
    "filter": (lambda: list(B.filter(pages=3)), 0.48),  # 0.31 sqlite / 0.41 pg
    "filter+exclude": (
        lambda: list(B.filter(pages__lt=3).exclude(title="x")),
        0.42,
    ),  # 0.28 sqlite / 0.36 pg
    "Q or": (lambda: list(B.filter(Q(pages=1) | Q(pages=2))), 0.45),  # 0.31 sqlite / 0.38 pg
    "order_by": (
        lambda: list(B.filter(pages__lt=3).order_by("-pages")),
        0.38,
    ),  # 0.23 sqlite / 0.31 pg
    "order_by reverse": (
        lambda: list(B.filter(pages__lt=3).order_by("pages").reverse()),
        0.38,
    ),  # 0.24 sqlite / 0.31 pg
    "slice": (lambda: list(B.filter(pages__gt=1)[:3]), 0.45),  # 0.29 sqlite / 0.39 pg
    "slice offset": (lambda: list(B.order_by("pk")[2:5]), 0.39),  # 0.22 sqlite / 0.32 pg
    "distinct": (lambda: list(B.filter(pages__lt=3).distinct()), 0.45),  # 0.29 sqlite / 0.39 pg
    "only": (lambda: list(B.filter(pages__lt=3).only("title")), 0.55),  # 0.39 sqlite / 0.48 pg
    "defer": (lambda: list(B.filter(pages__lt=3).defer("doc")), 0.48),  # 0.32 sqlite / 0.41 pg
    "select_related": (
        lambda: list(B.filter(pages__lt=3).select_related("author")),
        0.37,
    ),  # 0.23 sqlite / 0.30 pg
    "prefetch_related": (
        lambda: list(B.filter(pages__lt=3).prefetch_related("author")),
        0.80,
    ),  # 0.67 sqlite / 0.71 pg
    "Prefetch object": (
        lambda: list(A.filter(pk__lte=2).prefetch_related(Prefetch("books"))),
        0.55,
    ),  # 0.43 sqlite / 0.46 pg
    "values": (lambda: list(B.filter(pages__lt=3).values("title")), 0.58),  # 0.42 sqlite / 0.51 pg
    "values_list": (
        lambda: list(B.filter(pages__lt=3).values_list("title", "pages")),
        0.56,
    ),  # 0.40 sqlite / 0.49 pg
    "values_list flat": (
        lambda: list(B.filter(pages__lt=3).values_list("pk", flat=True)),
        0.59,
    ),  # 0.43 sqlite / 0.52 pg
    "annotate F": (
        lambda: list(B.filter(pages__lt=3).annotate(x=F("pages") + 1)),
        0.48,
    ),  # 0.34 sqlite / 0.41 pg
    "annotate Count": (
        lambda: list(A.filter(pk__lte=2).annotate(n=Count("books"))),
        0.47,
    ),  # 0.33 sqlite / 0.40 pg
    "annotate + filter": (
        lambda: list(A.annotate(n=Count("books")).filter(n__gt=0, pk__lte=2)),
        0.45,
    ),  # 0.32 sqlite / 0.38 pg
    "values + annotate": (
        lambda: list(B.filter(pages__lt=3).values("author").annotate(c=Count("pk"))),
        0.49,
    ),  # 0.35 sqlite / 0.42 pg
    "alias + filter": (
        lambda: list(B.alias(x=F("pages")).filter(x=1)),
        0.57,
    ),  # 0.43 sqlite / 0.51 pg
    "get(pk)": (lambda: B.get(pk=1), 0.48),  # 0.31 sqlite / 0.41 pg
    "get(title)": (lambda: B.get(title="t3"), 0.48),  # 0.32 sqlite / 0.41 pg
    "first": (lambda: B.filter(pages=3).first(), 0.39),  # 0.24 sqlite / 0.32 pg
    "last": (lambda: B.filter(pages=3).last(), 0.39),  # 0.24 sqlite / 0.32 pg
    "count": (lambda: B.filter(pages__gt=1).count(), 0.42),  # 0.27 sqlite / 0.36 pg
    "count all": (lambda: B.count(), 0.49),  # 0.32 sqlite / 0.42 pg
    "exists": (lambda: B.filter(pages=3).exists(), 0.54),  # 0.39 sqlite / 0.48 pg
    "iterator": (lambda: list(B.filter(pages__lt=3).iterator()), 0.66),  # 0.30 sqlite / 0.59 pg
    "in_bulk": (lambda: B.in_bulk([1, 2]), 0.53),  # 0.39 sqlite / 0.47 pg
    "aggregate": (lambda: B.aggregate(m=Max("pages")), 1.05),  # 0.99 sqlite / 0.99 pg
    "join filter": (
        lambda: list(B.filter(author__name="a1", pages__lt=3)),
        0.41,
    ),  # 0.27 sqlite / 0.34 pg
    "reverse fk filter": (
        lambda: list(A.filter(books__pages__lt=3)),
        0.47,
    ),  # 0.33 sqlite / 0.40 pg
    "json key": (lambda: list(B.filter(doc__z=1)), 0.47),  # 0.30 sqlite / 0.41 pg
    "isnull": (lambda: list(B.filter(author__isnull=True)), 0.45),  # 0.29 sqlite / 0.39 pg
    "in list": (lambda: list(B.filter(pk__in=[1, 2, 3])), 0.52),  # 0.36 sqlite / 0.45 pg
    "using": (lambda: list(B.using("default").filter(pages=1)), 0.49),  # 0.32 sqlite / 0.42 pg
    "chained": (
        lambda: list(B.filter(pages__gt=1).select_related("author").order_by("-pk")[:5]),
        0.35,
    ),
    # related managers (`_known_related_objects`): hydrated natively, owner attached per row.
    "related manager all": (
        lambda: list(_related_author().books.all()[:3]),
        0.68,
    ),  # 0.55 sqlite / 0.62 pg
    "related manager filter": (
        lambda: list(_related_author().books.filter(pages__lt=30)),
        0.75,
    ),  # 0.64 sqlite / 0.69 pg
    # a project's own QuerySet class: as cheap as Django's when it only adds to it
    "custom queryset filter": (lambda: list(CustomQuerySet(Book).short()), 0.50),
    "custom queryset get": (lambda: CustomQuerySet(Book).get(pk=1), 0.50),
    "custom queryset count": (lambda: CustomQuerySet(Book).short().count(), 0.44),
    # --- known fallbacks: correct, served by stock, and not allowed to get costlier ---
    "values(alias=F)": (
        lambda: list(B.filter(pages__lt=3).values(t=F("title"))),
        1.06,
    ),  # 1.03 sqlite / 1.03 pg (records then realizes the filter)
    "count of a slice": (
        lambda: B.filter(pages__gt=1)[:3].count(),
        0.40,
    ),  # 0.23 sqlite / 0.31 pg
    # Subqueries go straight to stock (lazy.record._has_subquery / _subquery_args). `in queryset` still
    # records the inner A.filter() and then realizes it: cheaper recording (step 7) moves that.
    "in queryset": (
        lambda: list(B.filter(pages__lt=3, author__in=A.filter(name="a1"))),
        1.03,
    ),  # 0.99 sqlite / 1.00 pg
    "annotate Subquery": (
        lambda: list(
            A.annotate(m=Subquery(B.filter(author=OuterRef("pk")).values("pages")[:1]))[:3]
        ),
        1.03,
    ),  # 1.00 sqlite / 1.01 pg
    "filter Exists": (
        lambda: list(A.filter(Exists(B.filter(author=OuterRef("pk"), pages=1)))),
        1.03,
    ),  # 1.00 sqlite / 1.00 pg
    "custom queryset overriding _clone": (
        lambda: list(CloneQuerySet(Book).filter(pages__lt=3).order_by("pk")),
        1.0,
    ),
    "select_for_update": (_for_update, 1.03),  # 0.93 sqlite / 0.97 pg
}

# --- known regressions: slower than stock today (frames here, or wall-clock in scaling.py's
# fixed workloads). Each step of the perf plan moves its own forms into FORMS with a ceiling
# <= 1.0. Writes are idempotent: no row changes.


def _save():
    obj = _one_book()
    obj.save()


def _one_book(_cache={}):  # noqa: B006 - one instance per process is the point
    if "obj" not in _cache:
        _cache["obj"] = B.order_by("pk").first()
    return _cache["obj"]


def _update():
    with transaction.atomic():
        B.filter(pk=_one_book().pk).update(pages=F("pages"))


def _delete():
    with transaction.atomic():
        B.filter(pages=-1).delete()


REGRESSIONS = {
    # Writes run stock (mode.py): save() pays only the stock-mode gates. A write at the end of a
    # lazy chain (filter().update()) also pays for recording the filter, which the write then
    # replays onto a real queryset: recording is the floor (filter() can't know a write follows).
    "save": (_save, 1.06),  # 1.02 sqlite / 1.02 pg
    "update": (_update, 1.08),  # 1.05 sqlite / 1.04 pg
    "delete": (_delete, 1.08),  # 1.05 sqlite / 1.04 pg
    # read terminals that fall back: handed to the real queryset in one step (lazy.queryset._realized_call)
    "filter().aggregate()": (
        lambda: B.filter(pages__lt=500).aggregate(m=Max("pages")),
        1.07,
    ),  # 1.04 sqlite / 1.04 pg
    "union": (
        lambda: list(B.filter(pages=1).union(B.filter(pages=2))),
        1.08,
    ),  # 1.05 sqlite / 1.04 pg
    "extra": (
        lambda: list(B.filter(pages__lt=3).extra(select={"x": "1"})),
        1.08,
    ),  # 1.05 sqlite / 1.05 pg
    # annotated count()/exists(): param-free annotations are cached under the whole lazy shape
    "annotate Sum exists": (
        lambda: B.order_by("pk").annotate(s=Sum("pages")).filter(pages__lt=3).exists(),
        0.40,
    ),  # 0.28 sqlite / 0.36 pg (1.14 before whole-shape caching)
    "annotate Sum count": (
        lambda: B.order_by("pk").annotate(s=Sum("pages")).filter(pages__lt=3).count(),
        0.37,
    ),  # 0.27 sqlite / 0.33 pg (1.14)
    "annotate Count exists": (
        lambda: A.annotate(n=Count("books")).exists(),
        0.48,
    ),  # 0.38 sqlite / 0.44 pg (1.15)
    # A non-aggregate annotation that mint_exists() leaves to Django: the lazy verdict must
    # wait for that decision, not record "served" from the not-yet-filled first sight.
    "annotate F exists": (
        lambda: B.order_by("pk").annotate(x=F("pages") + 1).filter(pages__lt=3).exists(),
        1.35,
    ),  # 1.31 sqlite / 1.28 pg (1.42 before the verdict waited). F + 1 has a param: not cached.
    "annotate F count": (
        lambda: B.order_by("pk").annotate(x=F("pages") + 1).filter(pages__lt=3).count(),
        0.82,
    ),  # 0.76 sqlite / 0.78 pg
}

try:  # Django 6.1 fetch modes: FETCH_PEERS tracks peers per row on the fast path too
    from django.db.models.fetch_modes import FETCH_PEERS, FETCH_RAISE

    FORMS.update(
        {
            "fetch_mode peers": (
                lambda: list(B.fetch_mode(FETCH_PEERS).filter(pages__lt=10).order_by("pk")),
                0.50,
            ),
            "fetch_mode raise": (
                lambda: list(B.fetch_mode(FETCH_RAISE).filter(pages__lt=10).order_by("pk")),
                0.50,
            ),
            "fetch_mode peers select_related": (
                lambda: list(
                    B.fetch_mode(FETCH_PEERS).select_related("author").filter(pages__lt=3)
                ),
                1.03,
            ),
        }
    )
except ImportError:
    pass

ALL_FORMS = {**FORMS, **REGRESSIONS}


@pytest.fixture(scope="module")
def counts(data):
    return {
        name: {
            which: under(which, lambda fn=fn: steady_state_counts(fn))
            for which in ("stock", "mint")
        }
        for name, (fn, _ceiling) in ALL_FORMS.items()
    }


@pytest.mark.parametrize("name", ALL_FORMS)
def test_form_never_costs_more_than_its_ceiling(counts, name):
    (mint, _), (stock, _) = counts[name]["mint"], counts[name]["stock"]
    ceiling = ALL_FORMS[name][1]
    assert mint / stock <= ceiling, (
        f"{name}: mint {mint} frames / stock {stock} = {mint / stock:.2f} > {ceiling}"
    )


def test_fallbacks_are_the_only_forms_above_stock(counts):
    """Everything outside the explicit fallback block must beat stock outright."""
    fallbacks = {
        "values(alias=F)",
        "in queryset",
        "annotate Subquery",
        "filter Exists",
        "fetch_mode peers select_related",
        "select_for_update",
        "aggregate",
        *REGRESSIONS,
    }
    worse = {
        name: f"{c['mint'][0]}/{c['stock'][0]}"
        for name, c in counts.items()
        if name not in fallbacks and c["mint"][0] > c["stock"][0]
    }
    assert not worse, worse
