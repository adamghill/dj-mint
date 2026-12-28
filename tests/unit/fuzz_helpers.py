"""Differential-fuzzing support: random queryset chains, run once under dj_mint and once
under stock Django, compared on result *and* emitted SQL.

A chain is plain data - `(steps, slice, terminal)` - so failures print readably and hypothesis
can shrink them. `steps[0]` may be `("target", name)` to pick a model from TARGETS (default:
"book"). Step kinds: filter / exclude (kwargs dict), q (a Q tree), order_by, reverse,
select_related, prefetch_related, only, defer, distinct, annotate (named expression from the
target's table), tz (run the chain under another current timezone), related (start from a related
manager in RELATED_ROOTS instead of `model.objects`; first step only).

Candidate values deliberately include things that compare/hash equal but prepare differently
(1, 1.0, True, Decimal("1"), Decimal("1.0"), equal datetimes in different zones, str vs UUID):
a cache keyed on `==` instead of an exact key serves one value's params for another's. Results
are compared *type-strictly* for the same reason (`[1] == [1.0]` hides a Value(1)/Value(1.0)
mix-up).
"""

import datetime as dt
import os
import re
import traceback
import zoneinfo
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from django.db import connection
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    FilteredRelation,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
    Window,
)
from django.db.models.functions import Lower, Rank, RowNumber, Upper
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from helpers import stock
from testapp.models import Author, Book, Gadget, Place, Profile, Restaurant, Tag
from testapp.settings import is_postgres

UTC = dt.UTC
TOKYO = zoneinfo.ZoneInfo("Asia/Tokyo")

# --- targets --------------------------------------------------------------------------------

DEFAULT_LOOKUPS = ["", "__in", "__gt", "__isnull"]
TEXT_LOOKUPS = ["", "__in", "__gt", "__isnull", "__contains", "__iexact", "__startswith"]
DATE_LOOKUPS = ["", "__in", "__gt", "__lte", "__isnull", "__year", "__month"]
TIME_LOOKUPS = ["", "__in", "__gt", "__lte", "__isnull", "__year", "__month", "__date", "__hour"]


@dataclass
class Target:
    model: type
    fields: dict  # filter path -> candidate scalar values
    lookups: dict = field(default_factory=dict)  # filter path -> lookup suffixes (else default)
    selects: list = field(default_factory=list)
    prefetches: list = field(default_factory=list)
    orderings: list = field(default_factory=lambda: [("pk",), ("-pk",), ()])
    only: list = field(default_factory=list)
    value_fields: tuple = ("id",)
    annotations: dict = field(default_factory=dict)  # name -> factory()
    aggregates: dict = field(default_factory=dict)  # name -> factory() (kwargs for aggregate())
    pools: dict = field(default_factory=dict)  # full filter key -> candidate values (overrides)
    # annotation name -> (lookup suffix, candidate values) for filter(<name><suffix>=value)
    ann_filters: dict = field(default_factory=dict)
    # FilteredRelation name -> (relation, condition factory, filter path, candidate values)
    frs: dict = field(default_factory=dict)
    # forward relation the "touch" terminal loads on every row after the read (None: no load)
    touch: str | None = None

    def options(self):
        """[(kwarg key, kind)] with kind in scalar/in/isnull/text."""
        out = []
        for path in self.fields:
            for lookup in self.lookups.get(path, DEFAULT_LOOKUPS):
                kind = {"__in": "in", "__isnull": "isnull"}.get(lookup, "scalar")
                if lookup in ("__contains", "__iexact", "__startswith", "__icontains"):
                    kind = "text"
                if lookup in ("__year", "__month", "__hour", "__len"):
                    kind = "int"
                out.append((path + lookup, path, kind))
        return out


NUMS = [0, 1, 2, 1.0, 2.0, True, False, "1", "1.0", "2", None, Decimal("1"), Decimal("1.0")]

BOOK = Target(
    Book,
    fields={
        "title": NUMS,
        "pages": [0, 1, 2, 3, 1.0, True, "2"],
        "flag": [True, False, 1, 0, None],
        "author__name": NUMS,
        "author_id": [1, 2, 1.0, None],
        "author__city": ["nyc", None, "1"],
        "author__profile__bio": NUMS,
        # JSONField key transforms: the rhs is JSON-encoded, so 1 / 1.0 / True / "1" all differ
        "doc": [{"z": 1}, {"z": 1, "bb": "x", "k": 1}, None, 1, "x"],
        "doc__z": [0, 1, 2, 1.0, True, "1", None],
        "doc__bb": ["x", "y", None, 1],
        "doc__a__0": [1.5, 1, None],
    },
    lookups={
        "doc": ["", "__isnull"],
        "doc__z": ["", "__gt", "__in", "__isnull"],
        "doc__bb": ["", "__in", "__icontains", "__startswith"],
        "doc__a__0": ["", "__gt"],
        "title": TEXT_LOOKUPS,
        "author__name": TEXT_LOOKUPS,
        "author__profile__bio": TEXT_LOOKUPS,
        "pages": ["", "__in", "__gt", "__lte"],
    },
    pools={
        "doc__contains": [{"z": 1}, {"bb": "x"}, {}, {"z": 1.0}],
        "doc__contained_by": [{"z": 1, "bb": "x", "a": [1.5, None], "k": 1}, {}],
        "doc__has_key": ["z", "bb", "nope"],
        "doc__has_keys": [["z", "bb"], ["z", "q"]],
        "doc__has_any_keys": [["q", "bb"], ["q"]],
    },
    selects=[("author",), ("author__profile",)],
    touch="author",
    prefetches=[("author",)],
    orderings=[("pk",), ("-pages",), ("title", "pk"), ()],
    only=[("title",), ("pages", "title")],
    # author_id: an FK column leaves a trimmed, unreferenced join in alias_map, which a masked
    # (values()-subset) annotation over the same relation references (test_masked_annotation_keys).
    value_fields=("id", "title", "author_id"),
    annotations={
        "n": lambda: Count("author__books"),
        "author_name": lambda: F("author__name"),
        "plus": lambda: F("pages") + 1,
        "lit_int": lambda: Value(1),
        "lit_float": lambda: Value(1.0),
        "lit_true": lambda: Value(True),
        "lit_str": lambda: Value("1"),
        "lit_dec": lambda: Value(Decimal("1.0")),
        "flagged": lambda: Case(When(flag=True, then=Value("y")), default=Value("n")),
        "has_big": lambda: Exists(Book.objects.filter(author=OuterRef("author"), pages__gt=5)),
        "latest_pages": lambda: Subquery(
            Book.objects.filter(author=OuterRef("author")).order_by("-pages").values("pages")[:1]
        ),
        "rn": lambda: Window(RowNumber(), order_by=F("pk").asc()),
        "author_pages": lambda: Window(
            Sum("pages"), partition_by=F("author"), order_by=F("pk").asc()
        ),
    },
    ann_filters={
        "n": ("__gte", [0, 1, 2]),
        "plus": ("__gt", [1, 2, 1.0]),
        "lit_int": ("", [1, 1.0, True, 2]),
        "lit_str": ("", ["1", "2", 1]),
        "flagged": ("", ["y", "n"]),
        "has_big": ("", [True, False]),
        "latest_pages": ("__gt", [3, 3.0, 99]),
        "rn": ("__lte", [1, 3, 500]),
        "author_pages": ("__gt", [5, 100]),
    },
    frs={
        "big_author": ("author", lambda: Q(author__name="1"), "big_author__city", ["nyc", None]),
        "named": ("author", lambda: Q(author__city="nyc"), "named__name", ["1", "2.0", 1]),
    },
    aggregates={"c": lambda: {"c": Count("id"), "m": Max("pages"), "s": Sum("pages")}},
)

D = [dt.date(2024, 1, 3), "2024-01-03", dt.date(2024, 1, 5), dt.datetime(2024, 1, 3, tzinfo=UTC)]
GADGET = Target(
    Gadget,
    fields={
        "slug": ["g1", "g1.0", "g2", 1, None],
        "code": [UUID(int=2), str(UUID(int=2)), UUID(int=2).hex, str(UUID(int=3)).upper(), None],
        "price": [Decimal("1.50"), Decimal("1.5"), 1.5, 2, "1.50", True, None],
        "made": [
            dt.datetime(2024, 1, 3, tzinfo=UTC),
            dt.datetime(2024, 1, 3, 9, tzinfo=TOKYO),
            dt.datetime(2024, 1, 4, 12, 30, tzinfo=UTC),
            "2024-01-03T00:00:00Z",
        ],
        "day": D,
        "span": [dt.timedelta(days=1), dt.timedelta(hours=24), dt.timedelta(hours=1)],
        "ratio": [0.5, 1, 1.0, True, "0.5", 0, -0.0, 0.0],
        "ok": [True, False, 1, 0, None],
        "notes": ["n1", "1", "", None],
        "parent__slug": ["g1", "g2", None],
        "parent__parent__slug": ["g1", None],
        "parent_id": [1, 2, 1.0, None],
        "ref": ["g1", "g2", None],  # to_field=slug: the value is a slug, not a pk
        "ref__slug": ["g1", "g2"],
        "refs__slug": ["g3", "g4"],  # reverse FK on the to_field
        "children__slug": ["g3", "g4", None],  # reverse FK
        "maker__name": NUMS,
        "place__name": ["p1", "p2", None],
        "place__restaurant__rating": [Decimal("4.5"), Decimal("4.50"), 4.5, 4],  # MTI child
        "tags__label": ["django", "orm", "1"],  # M2M
    },
    lookups={
        "slug": TEXT_LOOKUPS,
        "notes": TEXT_LOOKUPS,
        "made": TIME_LOOKUPS,
        "day": DATE_LOOKUPS,
        "price": ["", "__in", "__gt", "__lte", "__isnull"],
        "ratio": ["", "__in", "__gt"],
        "ref": ["", "__in", "__isnull"],
        "maker__name": TEXT_LOOKUPS,
    },
    touch="parent",
    selects=[
        ("parent",),
        ("maker",),
        ("place",),
        ("parent", "maker"),
        ("ref",),
        ("parent__parent",),
    ],
    prefetches=[("tags",), ("children",), ("maker",)],
    orderings=[("pk",), ("-price",), ("day", "pk"), ("-made", "slug"), ()],
    only=[("slug",), ("price", "made"), ("parent__slug",)],
    value_fields=("id", "slug", "price", "made", "span", "maker_id"),
    annotations={
        "n_tags": lambda: Count("tags"),
        "maker_name": lambda: F("maker__name"),
        "n_kids": lambda: Count("children"),
        "total": lambda: Sum("price"),
        "double": lambda: F("price") * 2,
        "up": lambda: Upper("slug"),
        "low": lambda: Lower("slug"),
        "lit_int": lambda: Value(1),
        "lit_float": lambda: Value(1.0),
        "lit_dec": lambda: Value(Decimal("1.0")),
        "lit_uuid": lambda: Value(UUID(int=2)),
        "when": lambda: Case(When(price__gt=Decimal("1.5"), then=Value(1)), default=Value(0)),
        "exists_kid": lambda: Exists(Gadget.objects.filter(parent=OuterRef("pk"))),
        "sub_n": lambda: Subquery(
            Gadget.objects.filter(parent=OuterRef("pk"))
            .values("parent")
            .annotate(c=Count("pk"))
            .values("c")
        ),
        "sub_price": lambda: Subquery(
            Gadget.objects.filter(maker=OuterRef("maker"))
            .order_by("-price", "pk")
            .values("price")[:1]
        ),
        "rank": lambda: Window(Rank(), order_by=F("price").desc()),
        "running": lambda: Window(Sum("price"), partition_by=F("maker"), order_by=F("pk").asc()),
    },
    ann_filters={
        "n_tags": ("__gt", [0, 1]),
        "n_kids": ("__gte", [0, 1, 2]),
        "total": ("__gt", [Decimal("1"), 2, 1.5]),
        "double": ("__lte", [3, Decimal("3.0"), 3.0]),
        "up": ("", ["G1", "g1", 1]),
        "lit_int": ("", [1, 1.0, True]),
        "lit_dec": ("", [Decimal("1.0"), Decimal("1"), 1]),
        "when": ("", [0, 1, 1.0, True]),
        "exists_kid": ("", [True, False]),
        "sub_n": ("__gte", [1, 2]),
        "sub_price": ("__gt", [Decimal("1"), 1.5]),
        "rank": ("__lte", [1, 3, 20]),
        "running": ("__gt", [Decimal("2"), 5]),
    },
    frs={
        "kids": (
            "children",
            lambda: Q(children__price__gt=Decimal("1.5")),
            "kids__slug",
            ["g3", "g4", "g9", None],
        ),
        "my_tags": ("tags", lambda: Q(tags__label="django"), "my_tags__label", ["django", "1"]),
        "mk": ("maker", lambda: Q(maker__name="1"), "mk__city", ["nyc", None]),
    },
    aggregates={
        "c": lambda: {"c": Count("id"), "m": Max("price"), "s": Sum("ratio")},
        "d": lambda: {"d": Max("day"), "t": Max("made")},
    },
)

TARGETS = {"book": BOOK, "gadget": GADGET}

# Related-manager roots per target (`author.books.all()`): their querysets carry
# `_known_related_objects`, so every row gets the owner attached. The owner is fetched per run.
RELATED_ROOTS = {
    "book": {
        "author1.books": lambda: Author.objects.get(name="1").books.all(),
        "author2.books": lambda: Author.objects.get(name="2.0").books.all(),
    },
    "gadget": {
        "maker.gadgets": lambda: Author.objects.get(name="1").gadgets.all(),
        "g1.children": lambda: Gadget.objects.get(slug="g1").children.all(),
        "g2.refs": lambda: Gadget.objects.get(slug="g2").refs.all(),
        "restaurant.gadgets": lambda: Restaurant.objects.get(name="p2").gadgets.all(),
    },
}

if is_postgres():
    from testapp.models import PgThing

    LISTS = [["a"], ["a", "b"], ["b"], [], ["1"], ["a", "a"]]
    INTS = [[1], [1, 2], [2], [], [1.0], [True], [1, None]]
    # A date gets a cast in `contains`' SQL that a range doesn't
    TIMES = [dt.datetime(2026, 1, d, 12, tzinfo=dt.UTC) for d in (1, 2, 5)]
    DATES = [dt.date(2026, 1, d) for d in (1, 2, 5)]
    SPANS = [(TIMES[0], TIMES[1]), (TIMES[0], TIMES[2]), (TIMES[1], None)]
    DAYS = [(DATES[0], DATES[1]), (DATES[0], DATES[2]), (DATES[1], None)]
    PGTHING = Target(
        PgThing,
        fields={
            "name": ["p1", "p2", "1", None],
            "tags": LISTS,
            "nums": INTS + [None],
            "grid": [[[1, 2], [3, 4]], [[1, 2]], None],
            "attrs": [{"k": "v"}, {"k": "v", "j": "w"}, {"k": None}, {}, None],
            "span": [*SPANS, None],
            "days": [*DAYS, None],
        },
        lookups={
            "name": TEXT_LOOKUPS,
            "tags": ["", "__contains", "__contained_by", "__overlap", "__len", "__isnull", "__in"],
            "nums": ["", "__contains", "__overlap", "__len", "__isnull", "__0", "__1_2"],
            "grid": ["", "__isnull", "__0_1"],
            "attrs": [
                "",
                "__contains",
                "__has_key",
                "__has_keys",
                "__has_any_keys",
                "__keys",
                "__isnull",
            ],
            "span": ["", "__contains", "__overlap", "__isnull"],
            "days": ["", "__contains", "__overlap", "__isnull"],
        },
        pools={
            "tags__contains": LISTS,
            "tags__contained_by": LISTS,
            "tags__overlap": LISTS,
            "nums__contains": INTS,
            "nums__overlap": INTS,
            "attrs__contains": [{"k": "v"}, {"j": "w"}, {}, {"k": "x"}],
            "span__contains": [*TIMES, *SPANS, *DATES],
            "span__overlap": SPANS,
            "days__contains": [*DATES, *DAYS, *TIMES],
            "days__overlap": DAYS,
            "tags__len": [0, 1, 2],
            "nums__len": [0, 1, 2],
            "nums__0": [1, 2, 1.0, True, "1"],
            "nums__1_2": [[1], [2], [1, 2]],
            "grid__0_1": [[1, 2], [3, 4], [1]],
            "attrs__has_key": ["k", "j", "zz", 1],
            "attrs__has_keys": [["k"], ["k", "j"], ["zz"]],
            "attrs__has_any_keys": [["k", "zz"], ["zz"], ["j"]],
            "attrs__keys": [["k"], ["j", "k"], []],
        },
        orderings=[("pk",), ("-name", "pk"), ("tags", "pk"), ()],
        only=[("name",), ("tags", "attrs")],
        value_fields=("id", "name", "tags", "nums", "attrs"),
        annotations={"lit": lambda: Value(1), "up": lambda: Upper("name")},
        aggregates={"c": lambda: {"c": Count("id"), "m": Max("name")}},
    )
    TARGETS["pgthing"] = PGTHING

try:  # Django 6.1+
    from django.db.models import fetch_modes as _fetch_modes

    FETCH_MODES = {
        "one": _fetch_modes.FETCH_ONE,
        "peers": _fetch_modes.FETCH_PEERS,
        "raise": _fetch_modes.FETCH_RAISE,
    }
except ImportError:
    FETCH_MODES = {}

STEP_KINDS = [
    "filter",
    "filter",
    "filter",
    "exclude",
    "q",
    "order_by",
    "select_related",
    "prefetch_related",
    "only",
    "defer",
    "distinct",
    "annotate",
    "annotate",
    "filter_ann",
    "filter_ann",
    "fr",
    "reverse",
    "tz",
]
if FETCH_MODES:
    STEP_KINDS.append("fetch_mode")
SLICES = [None, None, (0, 3), (2, 5), (1, None)]
TERMINALS = [
    "list",
    "count",
    "exists",
    "values",
    "vlist",
    "flat",
    "iterator",
    "first",
    "last",
    "get",
    "get_pk1",
    "get_pk7",
    "aggregate",
    "values_annotate",
    "in_bulk",
    "touch",
]
ZONES = ["UTC", "Asia/Tokyo", "America/New_York"]

# kept for tests that pin the original Book-only fuzzer
FIELDS = BOOK.fields
ORDERINGS = BOOK.orderings


def create_pg_rows():
    from testapp.models import PgThing

    rows = [
        PgThing(name="p1", tags=["a"], nums=[1, 2], grid=[[1, 2], [3, 4]], attrs={"k": "v"}),
        PgThing(name="p2", tags=["a", "b"], nums=[1], grid=None, attrs={"k": "v", "j": "w"}),
        PgThing(name="1", tags=[], nums=None, grid=[[1, 2]], attrs=None),
        PgThing(name="p4", tags=["b"], nums=[2, None], grid=None, attrs={"k": None}),
        PgThing(name="p5", tags=["1", "a"], nums=[], grid=[[3, 4]], attrs={}),
    ]
    for row, span, days in zip(rows, [*SPANS, None, SPANS[0]], [*DAYS, None, DAYS[0]], strict=True):
        row.span, row.days = span, days
    PgThing.objects.bulk_create(rows)
    return lambda: PgThing.objects.all().delete()


def create_rows():
    """Rows where `1` and `1.0` (as titles/names/bios) match different books, plus a connected
    graph of gadgets (parents, to_field refs, makers, places, tags). Returns a cleanup callable."""
    a1 = Author.objects.create(name="1", city="nyc")
    a2 = Author.objects.create(name="2.0")
    p = Profile.objects.create(author=a1, bio="1")
    books = [
        Book.objects.create(
            title=str(i % 4) + ("" if i % 2 else ".0"),
            pages=i,
            author=[a1, a2, None][i % 3],
            flag=bool(i % 2),
            doc={"z": i % 4, "a": [1.5, None], "bb": "x" if i % 2 else "y", "k": i},
        )
        for i in range(12)
    ]
    t1, t2 = Tag.objects.create(label="django"), Tag.objects.create(label="1")
    places = [
        Place.objects.create(name="p1", code=UUID(int=100)),
        Restaurant.objects.create(
            name="p2",
            code=UUID(int=101),
            rating=Decimal("4.50"),
            opened=dt.datetime(2024, 1, 1, tzinfo=UTC),
        ),
    ]
    gadgets = []
    for i in range(1, 13):
        g = Gadget.objects.create(
            slug=f"g{i}" if i % 5 else f"g{i}.0",
            code=UUID(int=(i % 4) + 1),
            price=Decimal(f"{(i % 4) + 0.5:.2f}"),
            made=dt.datetime(2024, 1, 1 + i % 5, i % 24, tzinfo=UTC),
            day=dt.date(2024, 1, 1 + i % 6),
            span=dt.timedelta(hours=(i % 3) * 12 + 1),
            ratio=[0.5, 1.0, 0.0][i % 3],
            notes=[None, "n1", "1", ""][i % 4],
            ok=bool(i % 2),
            parent=gadgets[(i - 1) // 2 - 1] if i > 2 else None,
            maker=[a1, a2, None][i % 3],
            place=[places[0], places[1], None][i % 3],
        )
        gadgets.append(g)
    for i, g in enumerate(gadgets):
        if i % 3 == 0:
            g.ref = gadgets[(i + 1) % len(gadgets)]
            g.save()
        g.tags.add(*[[t1], [t2], [t1, t2], []][i % 4])

    cleanup_pg = create_pg_rows() if is_postgres() else (lambda: None)

    def cleanup():
        cleanup_pg()
        for g in gadgets:
            g.tags.clear()
            g.delete()
        for pl in places:
            pl.delete()
        for t in (t1, t2):
            t.delete()
        for b in books:
            b.delete()
        p.delete()
        a1.delete()
        a2.delete()

    return cleanup


# --- applying a chain -----------------------------------------------------------------------


def _split_target(steps):
    if steps and steps[0][0] == "target":
        return TARGETS[steps[0][1]], steps[1:]
    return BOOK, steps


def _target_name(target):
    return next(name for name, t in TARGETS.items() if t is target)


def build_q(spec):
    """("q", connector, negate, [(key, value) | nested spec, ...]) -> Q."""
    _, connector, negate, items = spec
    parts = [build_q(i) if i and i[0] == "q" else Q(**{i[0]: i[1]}) for i in items]
    q = parts[0]
    for part in parts[1:]:
        q = (q | part) if connector == "or" else (q & part)
    return ~q if negate else q


class CustomQuerySet(QuerySet):
    """A project's own QuerySet class, wrapping _fetch_all() as django-auto-prefetch does."""

    def _fetch_all(self):
        super()._fetch_all()


def on_custom_queryset(chain):
    """`chain`, starting from CustomQuerySet instead of `model.objects`."""
    steps, *rest = chain
    at = 1 if steps and steps[0][0] == "target" else 0
    if steps[at:] and steps[at][0] == "related":  # a related manager brings its own queryset
        return chain
    return ([*steps[:at], ("custom", None), *steps[at:]], *rest)


def build_queryset(chain):
    steps, sl, term = chain
    target, steps = _split_target(steps)
    qs = target.model.objects.all()
    tz = None
    for kind, arg in steps:
        if kind == "related":
            qs = RELATED_ROOTS[_target_name(target)][arg]()
        elif kind == "custom":
            qs = CustomQuerySet(target.model)
        elif kind == "tz":
            tz = arg
        elif kind == "fetch_mode":
            qs = qs.fetch_mode(FETCH_MODES[arg])
        elif kind in ("filter", "exclude"):
            qs = getattr(qs, kind)(**arg)
        elif kind == "filter_mutated":
            # The caller changes the list after filter(): stock captured it inside filter(),
            # and the lazy chain must not read the change. A fresh list per run, since a chain
            # runs under both mint and stock.
            key, before, after = arg
            values = list(before)
            qs = qs.filter(**{key: values})
            values[:] = after
        elif kind == "q":
            qs = qs.filter(build_q(arg))
        elif kind == "annotate":
            qs = qs.annotate(**{arg: target.annotations[arg]()})
        elif kind == "filter_ann":
            qs = qs.filter(**{arg[0] + arg[1]: arg[2]})
        elif kind == "fr":
            name, value = arg
            relation, condition, path, _pool = target.frs[name]
            qs = qs.annotate(**{name: FilteredRelation(relation, condition=condition())})
            qs = qs.filter(**{path: value})
        elif kind == "distinct":
            qs = qs.distinct()
        else:  # order_by / select_related / prefetch_related / only / defer / reverse
            qs = getattr(qs, kind)(*arg)
    if sl and term not in ("first", "last", "in_bulk", "get", "get_pk1", "get_pk7"):
        qs = qs[sl[0] : sl[1]]
    return target, qs, tz


def instance_state(obj, depth=3):
    """Comparable snapshot of an instance incl. deferred-ness and loaded relations.

    Relation caches are cyclic (a prefetched child caches its `parent`, which caches its
    children...), so recursion is bounded; past the bound only identity (class, pk) is kept."""
    if depth == 0:
        return (type(obj).__name__, obj.pk)
    d = {k: v for k, v in obj.__dict__.items() if k not in ("_state", "_prefetched_objects_cache")}
    st = obj._state
    cache = {
        k: (instance_state(v, depth - 1) if v is not None and hasattr(v, "_state") else v)
        for k, v in st.__dict__.get("fields_cache", {}).items()
    }
    pre = {
        k: [instance_state(o, depth - 1) for o in v]
        for k, v in getattr(obj, "_prefetched_objects_cache", {}).items()
    }
    # Django 6.1 fetch modes: the mode object and the peer group (by pk, in row order).
    mode = type(st.__dict__["fetch_mode"]).__name__ if "fetch_mode" in st.__dict__ else None
    peers = st.__dict__.get("peers")
    if peers is not None:
        peers = [None if (p := ref()) is None else p.pk for ref in peers]
        if _ROW_ORDER_UNSPECIFIED:  # peers follow row order, which is then arbitrary
            peers = sorted(peers, key=repr)
    return (type(obj).__name__, d, st.adding, st.db, cache, pre, mode, peers)


def typed(x):
    """Type-strict normal form: 1, 1.0, True and Decimal(1) all compare equal in Python."""
    if isinstance(x, dict):
        return {k: typed(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [typed(v) for v in x]
    if hasattr(x, "_state"):
        return typed(instance_state(x))
    if isinstance(x, Decimal):
        return ("Decimal", str(x))
    return (type(x).__name__, x)


def apply_chain(chain):
    target, qs, tz = build_queryset(chain)
    term = chain[2]
    if tz:
        timezone.activate(zoneinfo.ZoneInfo(tz))
    global _ROW_ORDER_UNSPECIFIED
    unspecified = connection.vendor == "postgresql" and not _total_order(qs)
    # "window": which rows an unordered OFFSET/LIMIT picks is itself unspecified, so the queries
    # that depend on *which* rows came back (deferred loads, prefetch) can't be compared either.
    _ROW_ORDER_UNSPECIFIED = ("window" if qs.query.is_sliced else True) if unspecified else False
    try:
        return _canonical(term, qs, typed(_terminal(target, qs, term)))
    finally:
        if tz:
            timezone.deactivate()


# Set by apply_chain() for the chain being run: row order is not fully specified, so SQL that is
# *built from the rows* (prefetch_related's `IN (<ids of the main query's rows>)`) may list the
# same ids in a different order. Only the order inside an IN list is normalised, never the rest.
_ROW_ORDER_UNSPECIFIED = False
_IN_TUPLES = re.compile(r"\bIN \(((?:\([^()]*\), )*\([^()]*\))\)")  # IN ((2), (1))  (Django 6.1)
_IN_FLAT = re.compile(r"\bIN \(([^()]*)\)")  # IN (2, 1)


def _normalise_sql(sql):
    if not _ROW_ORDER_UNSPECIFIED:
        return sql
    sql = _IN_TUPLES.sub(lambda m: "IN (" + ", ".join(sorted(m.group(1).split(", "))) + ")", sql)
    return _IN_FLAT.sub(lambda m: "IN (" + ", ".join(sorted(m.group(1).split(", "))) + ")", sql)


def _total_order(qs):
    """True when row order is fully specified: the ordering ends in the primary key."""
    return any(isinstance(o, str) and o.lstrip("-") in ("pk", "id") for o in qs.query.order_by)


def _canonical(term, qs, out):
    """Drop what the database does not promise, so only real differences remain.

    On Postgres, rows that tie on the ORDER BY key (or have no ORDER BY) come back in any order,
    and which rows an OFFSET/LIMIT window - or first()/last() - picks among ties is unspecified: a
    planner change between the mint pass and the stock pass (autovacuum/ANALYZE on a fresh CI
    database) makes two runs of the *same SQL* disagree. Unless the ordering ends in the primary
    key, keep the row *multiset* when the whole result is requested, and only the size/type when
    a window or a single arbitrary row is. The SQL text is always compared exactly (see run()),
    and SQLite - which is deterministic - stays fully strict."""
    if connection.vendor != "postgresql" or _total_order(qs):
        return out
    if term in ("first", "last"):
        return type(out).__name__ if not isinstance(out, tuple) else out[:1]
    if isinstance(out, list):
        if qs.query.is_sliced:
            return ("unordered window", len(out))
        return sorted(out, key=repr)
    if term == "aggregate" and qs.query.is_sliced:
        return ("unordered window", sorted(out))  # which rows were summed is unspecified
    return out


def _terminal(target, qs, term):
    match term:
        case "list":
            return list(qs)
        case "count":
            return qs.count()
        case "exists":
            return qs.exists()
        case "values":
            return list(qs.values(*target.value_fields))
        case "vlist":
            return list(qs.values_list(*target.value_fields[:2]))
        case "flat":
            return list(qs.values_list("pk", flat=True))
        case "iterator":
            return [instance_state(o) for o in qs.iterator()]
        case "first":
            return qs.first()
        case "last":
            return qs.last()
        case "get":
            return qs.get()
        case "get_pk1":
            return qs.get(pk=1)
        case "get_pk7":
            return qs.get(pk=7)
        case "aggregate":
            return qs.aggregate(**next(iter(target.aggregates.values()))())
        case "values_annotate":
            first = target.value_fields[1] if len(target.value_fields) > 1 else "pk"
            if qs.query.is_sliced:  # can't re-order a slice; group the sliced rows as they are
                return list(qs.values(first).annotate(c=Count("pk")))
            return list(qs.order_by().values(first).annotate(c=Count("pk")).order_by(first))
        case "in_bulk":
            return qs.in_bulk([1, 2, 3, 5])
        case "touch":
            # Load each row's first relation after the read: FETCH_PEERS batches it over the
            # row's peers, FETCH_RAISE refuses, FETCH_ONE queries per row. One (row, loaded) pair
            # per row, so _canonical() can treat it like a row list. Without a total order the
            # rows come back in any order on Postgres: touch them in pk order then, so the load
            # queries don't follow the arbitrary row order.
            objs = list(qs)
            if target.touch is None:
                return objs
            order = sorted(objs, key=lambda o: o.pk) if _ROW_ORDER_UNSPECIFIED else objs
            loaded = {}
            for obj in order:
                try:
                    rel = getattr(obj, target.touch)
                    loaded[id(obj)] = None if rel is None else rel.pk
                except Exception as e:
                    loaded[id(obj)] = type(e).__name__
            return [(obj, loaded[id(obj)]) for obj in objs]
    raise AssertionError(term)


# Postgres server-side cursors (iterator()) are numbered per connection: not a real difference.
_CURSOR_NAME = re.compile(r"_django_curs_\d+_sync_\d+")


def run(chain):
    """(outcome, [sql, ...]) - exceptions compare by type."""
    # The query log is a bounded deque (9000); CaptureQueriesContext slices it by index, which
    # silently breaks once it wraps. Start every run from an empty log.
    connection.queries_log.clear()
    try:
        with CaptureQueriesContext(connection) as ctx:
            out = apply_chain(chain)
    except Exception as e:
        if os.environ.get("FUZZ_TRACE"):  # debugging aid: show where an outcome-by-type came from
            traceback.print_exc()
        if type(e).__name__ in ("DoesNotExist", "MultipleObjectsReturned"):
            return ("EXC", type(e).__name__, str(e)), []  # get(): the message is part of the API
        return ("EXC", type(e).__name__), []
    sqls = [
        _normalise_sql(_CURSOR_NAME.sub("_django_curs_N", q["sql"])) for q in ctx.captured_queries
    ]
    if _ROW_ORDER_UNSPECIFIED == "window" and sqls:
        # Main query exact; the rest not even by count. Which rows an unordered window holds is
        # the database's choice (see _canonical()), and the follow-ups depend on the rows: a
        # `touch` loads one author per row that has one, so a window that picked one more such
        # row runs one more query. Postgres re-planning between the mint and the stock pass did
        # exactly that once (filter(author__profile__bio__isnull=True)[1:], 4 loads vs 3) with
        # byte-identical SQL. SQLite, and any ordered read, still compare every query.
        sqls = [sqls[0], "+row-dependent queries (not compared: unordered window)"]
    return out, sqls


def differential(chains):
    """Run `chains` in order under dj_mint (caches stay warm across chains, like a real
    process), then again under stock. Returns the (chain, mint, stock) mismatches."""
    mint = [run(c) for c in chains]
    with stock():
        expected = [run(c) for c in chains]
    suspects = [(c, m, s) for c, m, s in zip(chains, mint, expected, strict=True) if m != s]
    return [x for x in suspects if not _nondeterministic(*x)]


def _nondeterministic(chain, _mint_first, stock_first):
    """True when the mismatch is the database's, not ours.

    Without an ORDER BY (an empty order_by(), a join that Postgres plans differently after
    VACUUM/ANALYZE ran between the two passes) row order and the rows an OFFSET/LIMIT window
    picks are unspecified, so two runs of the *same* SQL can disagree. Only stock-vs-stock
    disagreement is forgiven: a mint result that merely differs from a *stable* stock result
    is always reported (re-running mint would be warm, and could hide a first-use bug)."""
    with stock():
        return run(chain) != stock_first


# --- random generation ----------------------------------------------------------------------


def random_filter(rnd, target=BOOK):
    key, path, kind = rnd.choice(target.options())
    values = target.pools.get(key) or target.fields[path]
    if key in target.pools and kind != "in":
        return key, rnd.choice(values)
    if kind == "isnull":
        value = rnd.choice([True, False])
    elif kind == "in":
        value = [rnd.choice(values) for _ in range(rnd.randint(1, 3))]
        if rnd.random() < 0.5:
            # Equal raw, different prepared (0 / 0.0 / False on a CharField, Decimal("1") /
            # Decimal("1.0")): Django dedupes IN values *after* prep, so the placeholder count
            # depends on which spelling arrives. Random picks almost never hit this.
            twin = [w for w in values if w == value[0] and w is not value[0]]
            value.insert(rnd.randint(0, len(value)), rnd.choice(twin) if twin else value[0])
    elif kind == "text":
        value = rnd.choice(["1", "1.0", 1, 1.0, "g", "n"])
    elif kind == "int":
        value = rnd.choice([0, 1, 2, 3, 9, 2024])
    else:
        value = rnd.choice(values)
    return key, value


def random_filter_like(rnd, target, key):
    """Another random value for `key` (an __in list), by redrawing until the key comes up."""
    for _ in range(200):
        k, v = random_filter(rnd, target)
        if k == key:
            return k, v
    return key, []


def random_q(rnd, target, depth=0):
    n = rnd.randint(2, 3)
    items = [
        ("q", *random_q(rnd, target, depth + 1)[1:])
        if depth < 1 and rnd.random() < 0.25
        else random_filter(rnd, target)
        for _ in range(n)
    ]
    return ("q", rnd.choice(["or", "and"]), rnd.random() < 0.3, items)


def random_chain(rnd, target_name="book"):
    target = TARGETS[target_name]
    steps = [("target", target_name)] if target_name != "book" else []
    if (roots := RELATED_ROOTS.get(target_name)) and rnd.random() < 0.2:
        steps.append(("related", rnd.choice(sorted(roots))))
    annotated = []
    for _ in range(rnd.randint(0, 4)):
        kind = rnd.choice(STEP_KINDS)
        if kind in ("filter", "exclude"):
            key, value = random_filter(rnd, target)
            if kind == "filter" and key.endswith("__in") and rnd.random() < 0.3:
                _, after = random_filter_like(rnd, target, key)
                steps.append(("filter_mutated", (key, value, after)))
            else:
                steps.append((kind, {key: value}))
        elif kind == "q":
            steps.append((kind, random_q(rnd, target)))
        elif kind == "order_by":
            steps.append((kind, rnd.choice(target.orderings)))
        elif kind == "select_related" and target.selects:
            steps.append((kind, rnd.choice(target.selects)))
        elif kind == "prefetch_related" and target.prefetches:
            steps.append((kind, rnd.choice(target.prefetches)))
        elif kind in ("only", "defer") and target.only:
            steps.append((kind, rnd.choice(target.only)))
        elif kind == "annotate" and len(annotated) < 2:
            name = rnd.choice(sorted(target.annotations))
            if name not in annotated:
                annotated.append(name)
                steps.append((kind, name))
                if name in target.ann_filters and rnd.random() < 0.6:
                    # filtering on the annotation (HAVING / QUALIFY / a plain WHERE over an
                    # expression) is where annotation shapes get interesting
                    lookup, pool = target.ann_filters[name]
                    steps.append(("filter_ann", (name, lookup, rnd.choice(pool))))
        elif kind == "filter_ann":
            candidates = [n for n in annotated if n in target.ann_filters]
            if candidates:
                name = rnd.choice(candidates)
                lookup, pool = target.ann_filters[name]
                steps.append((kind, (name, lookup, rnd.choice(pool))))
        elif kind == "fr" and target.frs:
            name = rnd.choice(sorted(target.frs))
            steps.append((kind, (name, rnd.choice(target.frs[name][3]))))
        elif kind == "tz":
            steps.append((kind, rnd.choice(ZONES)))
        elif kind == "fetch_mode":
            steps.append((kind, rnd.choice(sorted(FETCH_MODES))))
        elif kind in ("reverse", "distinct"):
            steps.append((kind, ()))
    return steps, rnd.choice(SLICES), rnd.choice(TERMINALS)
