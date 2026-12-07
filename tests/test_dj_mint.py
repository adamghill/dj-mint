"""dj_mint correctness tests.

Runs against a real app (tests/testapp) with dj_mint installed globally, on
in-memory SQLite by default or Postgres when DJ_MINT_TEST_DB is a URL-ish
"postgres:NAME" (host /tmp, user postgres):

    python tests/test_dj_mint.py
    DJ_MINT_TEST_DB=postgres:benchdb python tests/test_dj_mint.py

Every fast-path result is compared against stock Django (dj_mint uninstalled)
rather than against hand-written expectations.
"""

import json
import os
import sys
import unittest
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(__file__))

from django.conf import settings

if not settings.configured:
    db = os.environ.get("DJ_MINT_TEST_DB", "")
    if db.startswith("postgres:"):
        DATABASE = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db.split(":", 1)[1],
            "USER": "postgres",
            "HOST": os.environ.get("DJ_MINT_TEST_HOST", "/tmp"),
        }
        if pw := os.environ.get("DJ_MINT_TEST_PASSWORD"):
            DATABASE["PASSWORD"] = pw
    else:
        DATABASE = {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    settings.configure(
        DATABASES={"default": DATABASE},
        INSTALLED_APPS=["dj_mint", "testapp"],
        USE_TZ=True,
        SECRET_KEY="x",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )

import django

django.setup()

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db.models import FilteredRelation, JSONField, Prefetch, Q
from django.db.models.query import ModelIterable

import dj_mint
from dj_mint._djmint import convert_rows, hydrate_tree, serialize_tree
from testapp.models import Attachment, Author, Book, CustomInit, Profile

dj_mint.STRICT = True  # post-execute fallbacks are bugs; make them loud


@contextmanager
def stock():
    dj_mint.uninstall()
    try:
        yield
    finally:
        dj_mint.install()


def state(obj):
    """Comparable snapshot of an instance: __dict__ + _state + fields_cache tree."""
    d = {k: v for k, v in obj.__dict__.items() if k != "_state"}
    st = obj._state
    cache = {
        k: (state(v) if v is not None and hasattr(v, "_state") else v)
        for k, v in st.__dict__.get("fields_cache", {}).items()
    }
    return (type(obj), d, st.adding, st.db, cache)


def outcome(fn):
    try:
        r = fn()
        return sorted(r) if isinstance(r, dict) else r
    except Exception as e:
        return type(e)


def tree(obj, depth=2):
    """Like state() but follows reverse caches too (bounded, they're cyclic)."""
    if obj is None or depth == 0:
        return obj is None
    d = {k: v for k, v in obj.__dict__.items() if k != "_state"}
    cache = {k: tree(v, depth - 1) for k, v in obj._state.__dict__.get("fields_cache", {}).items()}
    return (type(obj).__name__, d, obj._state.adding, obj._state.db, cache)


def setUpModule():
    with connection.schema_editor() as ed:
        for m in (Author, Book, Profile, Attachment, CustomInit):
            ed.create_model(m)
    a1 = Author.objects.create(name="alice", city="nyc")
    Author.objects.create(name="bob")
    Profile.objects.create(author=a1, bio="hello")
    Book.objects.bulk_create(
        [
            Book(title=f"t{i}", pages=i, doc={"z": i, "a": [1.5, None], "bb": "x"}, author=a1)
            for i in range(150)
        ]
        + [Book(title="orphan", pages=0, doc=None, flag=False)]
    )
    Attachment.objects.create(title="f", file="x/a.txt")
    CustomInit.objects.create(a=1)


def tearDownModule():
    with connection.schema_editor() as ed:
        for m in (Book, Profile, Author, Attachment, CustomInit):
            ed.delete_model(m)


class Base(unittest.TestCase):
    def assertSameAsStock(self, make_qs, snapshot=state):
        with stock():
            expected = [snapshot(o) for o in make_qs()]
        it = make_qs()
        got = [snapshot(o) for o in it]
        self.assertEqual(got, expected)
        return got


class InstallTests(Base):
    def test_install_patches_in_place(self):
        self.assertIs(ModelIterable.__iter__, dj_mint.MintModelIterable.__iter__)
        self.assertIs(type(Book.objects.all()._iterable_class), type(ModelIterable))
        self.assertIs(Book.objects.all()._iterable_class, ModelIterable)  # class identity kept

    def test_uninstall_restores(self):
        with stock():
            self.assertIsNot(ModelIterable.__iter__, dj_mint.MintModelIterable.__iter__)

    def test_in_bulk_all_iterables(self):
        # issubclass() checks in in_bulk() must still see Django's classes.
        for make in (
            lambda: Book.objects.in_bulk(),
            lambda: Book.objects.values("id", "title").in_bulk(),
            lambda: Book.objects.values_list("id", "title").in_bulk(),
            lambda: Book.objects.values_list("id", "title", named=True).in_bulk(),
            lambda: Book.objects.values_list("id", flat=True).in_bulk(),
        ):
            with stock():
                expected = outcome(make)
            self.assertEqual(outcome(make), expected)  # incl. TypeError on old Django

    def test_prefetch_with_stock_subclass(self):
        class ThirdPartyIterable(ModelIterable):  # e.g. a library's iterable
            pass

        qs = Book.objects.all()
        qs._iterable_class = ThirdPartyIterable
        authors = list(Author.objects.prefetch_related(Prefetch("books", queryset=qs)))
        self.assertEqual(len(authors[0].books.all()), 150)

    def test_named_values_list(self):
        with stock():
            expected = list(Book.objects.values_list("id", "title", named=True))
        self.assertEqual(list(Book.objects.values_list("id", "title", named=True)), expected)


class HydrateTests(Base):
    def test_plain(self):
        self.assertSameAsStock(lambda: Book.objects.all())

    def test_forward_select_related(self):
        self.assertSameAsStock(lambda: Book.objects.select_related("author"), tree)

    def test_reverse_one_to_one(self):
        got = self.assertSameAsStock(lambda: Author.objects.select_related("profile"), tree)
        self.assertEqual(len(got), 2)
        alice = Author.objects.select_related("profile").get(name="alice")
        self.assertIs(alice.profile._state.fields_cache["author"], alice)
        bob = Author.objects.select_related("profile").get(name="bob")
        with self.assertRaises(Profile.DoesNotExist):
            _ = bob.profile

    def test_nested(self):
        self.assertSameAsStock(lambda: Book.objects.select_related("author__profile"), tree)

    def test_filtered_relation(self):
        def make():
            return (
                Author.objects.annotate(
                    t1=FilteredRelation("books", condition=Q(books__title="t1"))
                )
                .select_related("t1")
                .order_by("pk")
            )

        with stock():
            expected = [(tree(a), tree(getattr(a, "t1", None))) for a in make()]
        got = [(tree(a), tree(getattr(a, "t1", None))) for a in make()]
        self.assertEqual(got, expected)
        self.assertEqual(make()[0].t1.title, "t1")

    def test_defer_and_only(self):
        self.assertSameAsStock(lambda: Book.objects.only("id", "title"))
        self.assertSameAsStock(lambda: Book.objects.defer("doc"))
        b = Book.objects.only("id").first()
        self.assertEqual(b.pages, 0)  # lazy load still works

    def test_alias_takes_fast_path(self):
        from django.db.models import F

        self.assertSameAsStock(lambda: Book.objects.alias(p2=F("pages") * 2).filter(p2__gt=10))

    def test_annotations_take_fast_path(self):
        from django.db.models import Count, F

        for make in (
            lambda: Author.objects.annotate(n=Count("books")),
            lambda: Author.objects.annotate(n=Count("books")).filter(n__gte=0).order_by("pk"),
            lambda: Book.objects.annotate(pp=F("pages") * 2).order_by("pk"),
            lambda: Book.objects.only("id").annotate(n=Count("id")),
            lambda: Book.objects.select_related("author").annotate(n=Count("id")),
        ):
            self.assertSameAsStock(make)
            a = Author.objects.annotate(n=Count("books")).get(name="alice")
            self.assertEqual(a.n, 150)
            self.assertIn("n", a.__dict__)

    def test_file_field_takes_fast_path(self):
        self.assertIsNone(dj_mint.ineligible_reason(Attachment.objects.all()))
        self.assertSameAsStock(lambda: Attachment.objects.all())
        self.assertEqual(Attachment.objects.get().file.name, "x/a.txt")

    def test_custom_init_falls_back(self):
        self.assertEqual(dj_mint.ineligible_reason(CustomInit.objects.all()), "custom __init__")
        self.assertTrue(all(o.custom for o in CustomInit.objects.all()))

    def test_save_roundtrip(self):
        b = Book.objects.get(title="t3")
        b.title = "t3-changed"
        b.save()
        self.assertEqual(Book.objects.get(pk=b.pk).title, "t3-changed")
        Book.objects.filter(pk=b.pk).update(title="t3")

    def test_iterator_and_values(self):
        self.assertSameAsStock(lambda: Book.objects.iterator(chunk_size=7))
        for make in (
            lambda: list(Book.objects.values()),
            lambda: list(Book.objects.values("title", "doc", "author__name")),
            lambda: list(Book.objects.values_list("doc", "flag")),
            lambda: list(Book.objects.values_list("doc", flat=True)),
        ):
            with stock():
                expected = make()
            self.assertEqual(make(), expected)


class JsonFidelityTests(unittest.TestCase):
    """Native JSON decoding must equal JSONField.from_db_value exactly."""

    CASES = [
        '{"b": 1, "aa": 2, "a": 3}',
        '{"x": 1, "x": 2, "y": 3}',
        "123456789012345678901234567890",
        "-0",
        "-0.0",
        "0.1",
        "2.2250738585072011e-308",
        "9007199254740993.0",
        "1e400",
        "NaN",
        "Infinity",
        "-Infinity",
        "not json",
        "",
        '"\\ud800"',
        '"\\u00e9"',
        "[" * 200 + "]" * 200,
        '{"nested": {"k": [1, {"z": true, "a": false}]}}',
    ]

    def test_cases(self):
        field = JSONField()
        for raw in self.CASES:
            with self.subTest(raw=raw[:30]):
                conv = field.from_db_value
                expected = conv(raw, None, connection)
                got = convert_rows(
                    2, [], [(raw,)], [-1], [lambda v, c=conv: c(v, None, connection)]
                )[0]
                self.assertEqual(repr(got), repr(expected))
                if isinstance(expected, dict):
                    self.assertEqual(list(got), list(expected))  # key order


class SafetyTests(unittest.TestCase):
    def test_bad_specs_raise_not_crash(self):
        with self.assertRaises(ValueError):
            convert_rows(1, [], [(1,)], [0, 0, 0], [])
        with self.assertRaises(ValueError):
            serialize_tree((["a"], [7], -1, ()), [(1, 2)], [0, 0], [])
        with self.assertRaises(ValueError):
            hydrate_tree(
                (Book, ["a"], [9], -1, (), (0, None), (0, None), object, {}, []), [(1,)], [0], []
            )
        with self.assertRaises(ValueError):  # child pk_pos out of range
            serialize_tree((["a"], [0], -1, (("c", (["b"], [1], 5, ())),)), [(1, 2)], [0, 0], [])


class SerializeTests(unittest.TestCase):
    def test_flat_matches_values(self):
        with stock():
            expected = list(Book.objects.values())
        self.assertEqual(list(dj_mint.serialize(Book.objects.all())), expected)

    def test_nested(self):
        rows = list(dj_mint.serialize(Book.objects.select_related("author")))
        for d in rows:
            if d["author_id"] is None:
                self.assertIsNone(d["author"])
            else:
                self.assertEqual(
                    d["author"], {"id": d["author_id"], "name": "alice", "city": "nyc"}
                )

    def test_reverse_one_to_one_key(self):
        rows = {r["name"]: r for r in dj_mint.serialize(Author.objects.select_related("profile"))}
        self.assertEqual(rows["alice"]["profile"]["bio"], "hello")
        self.assertIsNone(rows["bob"]["profile"])

    def test_filtered_relation_keyed_by_alias(self):
        qs = (
            Author.objects.annotate(t1=FilteredRelation("books", condition=Q(books__title="t1")))
            .select_related("t1")
            .order_by("pk")
        )
        rows = list(dj_mint.serialize(qs))
        self.assertEqual(rows[0]["t1"]["title"], "t1")
        self.assertIsNone(rows[1]["t1"])
        self.assertNotIn("books", rows[0])

    def test_deferred(self):
        rows = list(dj_mint.serialize(Book.objects.only("id", "title")))
        self.assertEqual(set(rows[0]), {"id", "title"})

    def test_annotations_as_keys(self):
        from django.db.models import Count

        rows = list(dj_mint.serialize(Author.objects.annotate(n=Count("books")).order_by("pk")))
        self.assertEqual(rows[0]["n"], 150)
        self.assertEqual(rows[1]["n"], 0)
        self.assertEqual(list(rows[0]), ["id", "name", "city", "n"])

    def test_to_json_matches_django_encoder(self):
        qs = Book.objects.select_related("author")[:10]
        rows = list(dj_mint.serialize(qs))
        self.assertEqual(dj_mint.to_json(qs), json.dumps(rows, cls=DjangoJSONEncoder))

    def test_to_json_custom_encoder(self):
        qs = Book.objects.all()[:5]
        captured = []
        out = dj_mint.to_json(
            qs, encoder=lambda r: captured.append(r) or b"len:" + str(len(r)).encode()
        )
        self.assertEqual(out, b"len:5")
        self.assertEqual(captured[0], list(dj_mint.serialize(qs)))  # encoder got the dicts

    def test_fastqueryset_serialize_fallback_same_shape(self):
        fqs = dj_mint.MintQuerySet(model=Author)
        for make in (
            lambda q: q.select_related("profile"),
            lambda q: q.annotate(
                t1=FilteredRelation("books", condition=Q(books__title="t1"))
            ).select_related("t1"),
        ):
            expected = list(dj_mint.serialize(make(Author.objects.order_by("pk"))))
            orig = dj_mint._conversion_plan
            dj_mint._conversion_plan = lambda *a, **k: None
            try:
                rows = list(make(fqs.order_by("pk")).serialize())
            finally:
                dj_mint._conversion_plan = orig
            self.assertEqual(rows, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
