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
from django.db.models.base import ModelState
from django.db.models.query import ModelIterable

import dj_mint
from dj_mint._djmint import convert_rows, hydrate, hydrate_tree, serialize_tree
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


# ---------------------------------------------------------------------------
# Direct tests of the native module (src/lib.rs), independent of querysets.
# ---------------------------------------------------------------------------


def attnames(model):
    return [f.attname for f in model._meta.concrete_fields]


def proto():
    return dj_mint._state_proto("default", None)


def node(model, cols, pk_pos=-1, children=(), local=(0, None), remote=(0, None), extras=()):
    """A hydrate_tree spec node covering all of model's concrete fields."""
    return (
        model,
        attnames(model),
        list(cols),
        pk_pos,
        tuple(children),
        local,
        remote,
        ModelState,
        proto(),
        list(extras),
    )


def fail(v):
    raise AssertionError(f"helper should not have been called (got {v!r})")


class Boom(Exception):
    pass


def boom(*_):
    raise Boom


# Book row: id, title, pages, doc, flag, author_id; then Author: id, name, city.
BOOK = (1, "t", 10, {"a": 1}, True, 7)
AUTHOR = (7, "alice", "nyc")
BOOK_AUTHOR_OPS = [0] * 9


class NativeHydrateTests(unittest.TestCase):
    def test_matches_from_db(self):
        names = attnames(Book)
        expected = state(Book.from_db("default", names, BOOK))
        for row in (BOOK, list(BOOK)):
            with self.subTest(row_type=type(row).__name__):
                (obj,) = hydrate(Book, names, [row], ModelState, proto())
                self.assertEqual(state(obj), expected)
                self.assertFalse(obj._state.adding)  # attribute read, not just __dict__

    def test_skips_init(self):
        (obj,) = hydrate(CustomInit, ["id", "a"], [(1, 2)], ModelState, proto())
        self.assertEqual(obj.a, 2)
        self.assertFalse(hasattr(obj, "custom"))

    def test_state_is_per_instance_copy(self):
        p = proto()
        a, b = hydrate(Book, attnames(Book), [BOOK, BOOK], ModelState, p)
        self.assertIsNot(a._state, b._state)
        a._state.db = "other"
        self.assertEqual(b._state.db, "default")
        self.assertEqual(p["db"], "default")

    def test_bad_input_raises(self):
        names = attnames(Book)
        for rows, exc in (
            ([BOOK[:-1]], ValueError),  # too short
            ([BOOK + (0,)], ValueError),  # too long
            ([5], TypeError),  # not a sequence
            ([iter(BOOK)], TypeError),  # not a tuple or list
        ):
            with self.subTest(rows=rows), self.assertRaises(exc):
                hydrate(Book, names, rows, ModelState, proto())
        with self.assertRaises(TypeError):
            hydrate(Book, [*names[:-1], 3], [BOOK], ModelState, proto())


class NativeConvertTests(unittest.TestCase):
    def convert1(self, ops, helpers, *values):
        """Run each value through a one-column scalar plan."""
        return convert_rows(2, [], [(v,) for v in values], ops, helpers)

    def test_bool_op_matches_convert_booleanfield_value(self):
        values = [True, False, 1, 0, 1.0, 0.0, 2, -1, 2**70, -(2**70), 0.5, "1", b"0", None]
        got = self.convert1([2], [], *values)
        for v, g in zip(values, got, strict=True):
            expected = bool(v) if v in (0, 1) else v
            with self.subTest(v=v):
                # bools are singletons; everything else must be the same object
                self.assertIs(g, expected if isinstance(expected, bool) else v)

    def test_call_op_and_exceptions(self):
        got = convert_rows(1, [], [(1, "a")], [3, 4], [lambda v: v + 1, str.upper])
        self.assertEqual(got, [(2, "A")])
        with self.assertRaises(Boom):
            convert_rows(1, [], [(1,)], [3], [boom])

    def test_json_op(self):
        self.assertEqual(
            self.convert1([-1], [fail], b'{"a": [1, 2.5]}', '"x"', None),
            [{"a": [1, 2.5]}, "x", None],
        )
        seen = []
        fallback = [lambda v: seen.append(v) or "fallback"]
        transformed = {"already": "decoded"}  # e.g. a KeyTransform value
        got = self.convert1([-1], fallback, transformed, "not json", "NaN", 5)
        self.assertEqual(got, ["fallback"] * 4)
        self.assertEqual(seen, [transformed, "not json", "NaN", 5])
        with self.assertRaises(Boom):
            self.convert1([-1], [boom], "{")

    def test_kinds_with_list_rows(self):
        double = [lambda v: v * 10]
        self.assertEqual(convert_rows(0, ["a", "b"], [[1, 2]], [0, 3], double), [{"a": 1, "b": 20}])
        self.assertEqual(convert_rows(1, [], [[1, 2]], [0, 3], double), [(1, 20)])
        self.assertEqual(convert_rows(2, [], [[1, 2]], [3, 0], double), [10])

    def test_tuple_kind_passes_trailing_columns_through(self):
        self.assertEqual(convert_rows(1, [], [(1, 2, 3)], [3], [lambda v: -v]), [(-1, 2, 3)])

    def test_helper_mutating_list_row(self):
        row = [1, 2, 3]

        def clear(v):
            row.clear()
            return v

        self.assertEqual(convert_rows(1, [], [row], [3, 0, 0], [clear]), [(1, 2, 3)])
        self.assertEqual(row, [])

    def test_plan_validated_before_rows(self):
        # rows=[] proves these fail at parse time, not when a cell is converted
        for ops, helpers in (([3], []), ([4], [fail]), ([-2], [fail]), ([1], []), ([0, 2, 99], [])):
            with self.subTest(ops=ops), self.assertRaises(ValueError):
                convert_rows(1, [], [], ops, helpers)
        with self.assertRaises(ValueError):
            convert_rows(9, [], [], [0], [])

    def test_row_and_key_validation(self):
        with self.assertRaises(ValueError):
            convert_rows(1, [], [(1,)], [0, 0], [])
        with self.assertRaises(ValueError):
            convert_rows(0, ["a", "b"], [(1, 2)], [0], [])  # more keys than ops
        with self.assertRaises(TypeError):
            convert_rows(1, [], [5], [0], [])
        with self.assertRaises(TypeError):
            convert_rows(0, [1], [(1,)], [0], [])


class NativeTreeTests(unittest.TestCase):
    def book_author(self, pk_pos=0, **child):
        return node(Book, range(6), children=[node(Author, range(6, 9), pk_pos=pk_pos, **child)])

    def test_null_related_pk_skips_child(self):
        calls = []
        local = (2, lambda target, value: calls.append(("local", target, value)))
        remote = (2, lambda target, value: calls.append(("remote", target, value)))
        spec = self.book_author(local=local, remote=remote)
        rows = [BOOK + AUTHOR, BOOK[:-1] + (None, None, None, None)]
        with_author, orphan = hydrate_tree(spec, rows, BOOK_AUTHOR_OPS, [])
        author = calls[0][2]
        self.assertEqual(state(author)[1], {"id": 7, "name": "alice", "city": "nyc"})
        self.assertEqual(
            calls,
            [
                ("local", with_author, author),
                ("remote", author, with_author),
                ("local", orphan, None),  # child skipped; remote not called
            ],
        )

    def test_cache_and_setattr_setters(self):
        spec = self.book_author(local=(1, "author"), remote=(4, "back"))
        (book,) = hydrate_tree(spec, [BOOK + AUTHOR], BOOK_AUTHOR_OPS, [])
        author = book._state.fields_cache["author"]
        self.assertIs(book.author, author)
        self.assertIs(book.back, author)  # setattr(value=book, name, target=author)

    def test_extras_converted_and_set_via_setattr(self):
        spec = node(Book, range(6), extras=[("n", 6)])
        (book,) = hydrate_tree(spec, [BOOK + (21,)], [0] * 6 + [3], [lambda v: v * 2])
        self.assertEqual(book.n, 42)
        self.assertIn("n", book.__dict__)

    def test_helper_mutating_list_row(self):
        row = list(BOOK + AUTHOR)

        def clear(v):
            row.clear()
            return v

        ops = [3] + [0] * 8
        (book,) = hydrate_tree(self.book_author(local=(1, "author")), [row], ops, [clear])
        self.assertEqual(book._state.fields_cache["author"].name, "alice")

    def test_bad_specs_raise(self):
        # Malformed fields are TypeErrors naming the field, a missing field is an
        # IndexError, and bad column/pk indexes are ValueErrors.
        bad = (
            (self.book_author(local=(9, None)), TypeError),  # unknown setter kind
            (self.book_author(local=(1, 5)), TypeError),  # setter name not a str
            (node(Book, range(6))[:-1], IndexError),  # missing extras
            (node(Book, range(6), extras=[("n", 9)]), ValueError),  # extras col out of range
            (node(Book, [0, 1, 2, 3, 4, 9]), ValueError),  # col out of range
            (node(Book, range(5)), ValueError),  # attnames/cols mismatch
            (self.book_author(pk_pos=-1), ValueError),  # child pk_pos out of range
            (self.book_author(pk_pos=3), ValueError),
        )
        for spec, exc in bad:
            with self.subTest(spec=spec), self.assertRaises(exc):
                hydrate_tree(spec, [], BOOK_AUTHOR_OPS, [])

    def test_shape_errors_name_the_field(self):
        with self.assertRaises(TypeError) as cm:
            hydrate_tree(self.book_author(local=(9, None)), [], BOOK_AUTHOR_OPS, [])
        self.assertIn("RawModelNode.children", str(cm.exception))
        cause = cm.exception
        while cause.__cause__ is not None:
            cause = cause.__cause__
        self.assertIsInstance(cause, ValueError)
        self.assertIn("unknown setter kind 9", str(cause))


class NativeSerializeTests(unittest.TestCase):
    SPEC = (["id", "title"], [0, 1], -1, (("author", (["id", "name"], [2, 3], 0, ())),))

    def test_list_rows_and_null_child(self):
        rows = [[1, "t", 7, "alice"], (2, "u", None, None)]
        self.assertEqual(
            serialize_tree(self.SPEC, rows, [0, 0, 0, 0], []),
            [
                {"id": 1, "title": "t", "author": {"id": 7, "name": "alice"}},
                {"id": 2, "title": "u", "author": None},
            ],
        )

    def test_helper_mutating_list_row(self):
        row = [1, "t", 7, "alice"]

        def clear(v):
            row.clear()
            return v

        (d,) = serialize_tree(self.SPEC, [row], [3, 0, 0, 0], [clear])
        self.assertEqual(d["author"], {"id": 7, "name": "alice"})

    def test_bad_specs_raise(self):
        with self.assertRaises(ValueError):
            serialize_tree((["a", "b"], [0], -1, ()), [], [0], [])
        with self.assertRaises(TypeError):
            serialize_tree(([1], [0], -1, ()), [], [0], [])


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
