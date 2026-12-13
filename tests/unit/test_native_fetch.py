"""Native fetch_*(): the cursor_iter() fetch loop in Rust, feeding the builders."""

import pytest
from django.db import connection

from dj_mint._djmint import (
    convert_rows,
    fetch_convert,
    fetch_hydrate,
    fetch_serialize,
    hydrate_iter,
    parse_spec,
)
from dj_mint.conversion import conversion_plan
from dj_mint.execute import compile_query, execute_native
from dj_mint.specs import flat_spec, root_spec, serialize_root_spec
from helpers import state, stock, tree
from testapp.models import Author, Book


def _compiled(qs):
    compiler = qs.query.get_compiler("default")
    return compiler, compile_query(compiler)


def _fetch(qs, chunk_size=100):
    compiler, compiled = _compiled(qs)
    return compiler, execute_native(compiler, compiled, False, chunk_size)


def test_fetch_hydrate_flat():
    qs = Book.objects.order_by("pk")
    with stock():
        expected = [state(b) for b in qs]
    compiler, fetch = _fetch(qs)
    spec = flat_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    assert [state(b) for b in fetch_hydrate(spec, plan.ops, plan.helpers, fetch)] == expected


def test_fetch_hydrate_select_related():
    qs = Book.objects.select_related("author").order_by("pk")
    with stock():
        expected = [tree(b) for b in qs]
    compiler, fetch = _fetch(qs)
    spec = root_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    assert [tree(b) for b in fetch_hydrate(spec, plan.ops, plan.helpers, fetch)] == expected


def test_fetch_hydrate_chunks():
    """A chunk_size smaller than the row count exercises the fetchmany loop."""
    qs = Book.objects.order_by("pk")
    with stock():
        expected = [state(b) for b in qs]
    compiler, fetch = _fetch(qs, chunk_size=2)
    spec = flat_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    assert len(expected) > 2
    assert [state(b) for b in fetch_hydrate(spec, plan.ops, plan.helpers, fetch)] == expected


@pytest.mark.parametrize(
    "kind, keys",
    [(1, []), (0, ["id", "name", "city"]), (2, [])],
    ids=["tuples", "dicts", "scalars"],
)
def test_fetch_convert(kind, keys):
    qs = Author.objects.order_by("pk").values_list("id", "name", "city")
    with stock():
        expected = list(qs)
    compiler, fetch = _fetch(qs)
    plan = conversion_plan(compiler)
    out = fetch_convert(kind, keys, plan.ops, plan.helpers, fetch)
    if kind == 0:
        assert [tuple(r.values()) for r in out] == expected
    elif kind == 1:
        assert [tuple(r) for r in out] == expected
    else:
        assert out == [r[0] for r in expected]


def test_fetch_serialize():
    qs = Book.objects.select_related("author").order_by("pk")
    compiler, fetch = _fetch(qs)
    spec = serialize_root_spec(compiler)
    plan = conversion_plan(compiler)
    out = fetch_serialize(spec, plan.ops, plan.helpers, fetch)
    assert out[0]["title"] == "t0"
    assert out[0]["author"]["name"] == "alice"


def test_col_count_truncates_rows():
    """col_count slices each fetched row, like cursor_iter's [r[:col_count]]."""
    cursor = connection.cursor()
    cursor.execute("SELECT 1, 2, 3 UNION ALL SELECT 4, 5, 6")
    sentinel = connection.features.empty_fetchmany_value
    out = fetch_convert(1, [], [0, 0], [], (cursor, 100, sentinel, 2))
    assert [tuple(r) for r in out] == [(1, 2), (4, 5)]


class ChunkCursor:
    """Hands out fixed fetchmany() chunks, then the sentinel; records close()."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def fetchmany(self, size):
        return self.chunks.pop(0) if self.chunks else []

    def close(self):
        self.closed = True


class RowTuple(tuple):
    pass


ODD_CHUNKS = [
    [(1, "a"), (2, "b")],  # exact tuples: taken whole
    [(3, "c"), [4, "d"], (5, "e")],  # a list row: converted to a tuple, row by row
    [RowTuple((6, "f")), (7, "g")],  # a tuple subclass: emitted as is, row by row
    [(8, "h", "extra")],  # wider than ncols: passes through whole, like stock
    [],
]


@pytest.mark.parametrize("ops", [[0, 0], [0, 3]], ids=["all_pass", "converted"])
def test_fetch_convert_tuples_match_row_by_row(ops):
    """fetch_convert() may take an all-pass tuple chunk whole: the output must equal
    convert_rows() over the same rows, object for object."""
    helpers = [str.upper]
    rows = [r for chunk in ODD_CHUNKS for r in chunk]
    expected = convert_rows(1, [], rows, ops, helpers)
    cursor = ChunkCursor(ODD_CHUNKS[:-1])
    got = fetch_convert(1, [], ops, helpers, (cursor, 100, [], None))
    assert got == expected
    assert [type(r) for r in got] == [type(r) for r in expected]
    if ops == [0, 0]:  # pass-through: every tuple row is the fetched object itself
        for g, r in zip(got, rows, strict=True):
            assert (g is r) == (type(r) is not list)
    assert cursor.closed


def test_fetch_convert_short_row_in_a_chunk_raises_and_closes():
    cursor = ChunkCursor([[(1, "a")], [(2, "b"), (3,)]])
    with pytest.raises(ValueError, match="row has 1 values"):
        fetch_convert(1, [], [0, 0], [], (cursor, 100, [], None))
    assert cursor.closed


def test_fetch_convert_col_count_trims_every_chunk():
    cursor = ChunkCursor([[(1, "a", "x"), (2, "b", "y")], [(3, "c", "z")]])
    got = fetch_convert(1, [], [0, 0], [], (cursor, 100, [], 2))
    assert got == [(1, "a"), (2, "b"), (3, "c")]


def test_fetch_hydrate_reads_untrimmed_rows():
    """Model rows skip the col_count slice (the builders read their columns by index): same
    instances as with the rows pre-trimmed."""
    qs = Author.objects.order_by("pk")
    compiler, _ = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")
    with stock():
        expected = [state(a) for a in qs]
    cursor = connection.cursor()
    cursor.execute("SELECT id, name, city, 'extra' FROM testapp_author ORDER BY id")
    raw_rows = cursor.fetchall()
    width = len(spec.cols)
    fetch = (ChunkCursor([raw_rows]), 100, [], width)
    got = fetch_hydrate(spec, [0] * width, [], fetch)
    assert [state(a) for a in got] == expected


def test_cursor_closed_after_fetch():
    qs = Book.objects.order_by("pk")
    compiler, fetch = _fetch(qs)
    cursor = fetch[0]
    spec = flat_spec(compiler, qs, "default")
    fetch_hydrate(spec, [0] * len(spec.cols), [], fetch)
    with pytest.raises(Exception, match="closed"):
        cursor.fetchall()


def test_row_error_still_closes_cursor():
    """A bad row aborts the fetch, but cursor_iter's finally still runs."""
    cursor = connection.cursor()
    cursor.execute("SELECT 1, 2")
    sentinel = connection.features.empty_fetchmany_value
    qs = Author.objects.all()
    compiler, _ = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")  # expects 3 columns, rows have 2
    with pytest.raises(ValueError, match="row has 2 values"):
        fetch_hydrate(spec, [0] * len(spec.cols), [], (cursor, 100, sentinel, None))
    with pytest.raises(Exception, match="closed"):
        cursor.fetchall()


def test_parsed_spec_handles():
    """parse_spec()'s handle is accepted wherever a spec tuple is, and the plan
    caches reuse the same one per layout."""
    qs = Book.objects.select_related("author").order_by("pk")
    compiler, fetch = _fetch(qs)
    spec = root_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    handle = parse_spec(spec, len(plan.ops))
    assert tuple(handle.attnames) == tuple(spec.attnames)
    got = fetch_hydrate(handle, plan.ops, plan.helpers, fetch)
    with stock():
        expected = [tree(b) for b in qs]
    assert [tree(b) for b in got] == expected
    # Column-count validation still happens, once, at parse_spec() time.
    with pytest.raises(ValueError, match="out of range"):
        parse_spec(spec, 1)
    # The caches hand back the same parsed handle on a repeated layout.
    from dj_mint.specs import flat_query_plan

    qs = Book.objects.all()
    c1, _ = _compiled(qs)
    h1, _ = flat_query_plan(c1, qs, "default")
    c2, _ = _compiled(Book.objects.filter(pages__gt=0))
    h2, _ = flat_query_plan(c2, Book.objects.filter(pages__gt=0), "default")
    assert h1 is h2


def test_hydrate_iter_lazy_chunks_and_close():
    """RowIter fetches on demand: one fetchmany per next-batch, cursor closes
    on exhaustion and when the iterator is abandoned."""
    qs = Book.objects.order_by("pk")
    compiler, compiled = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)

    fetch = execute_native(compiler, compiled, True, 50)
    cursor = fetch[0]
    it = hydrate_iter(fetch, spec, plan.ops, plan.helpers)
    first = next(iter(it))  # pulls the first 50-row chunk, emits one object
    assert first.pk == qs[0].pk
    rest = list(it)
    assert len(rest) == Book.objects.count() - 1
    with pytest.raises(Exception, match="closed"):
        cursor.fetchall()  # exhausted -> cursor_iter's close ran
    with pytest.raises(StopIteration):
        next(it)

    # Abandoned mid-stream: close() shuts the cursor (wrapped generators
    # call it from a finally; RowIter.drop() can't touch Python safely).
    fetch2 = execute_native(*_compiled(qs), True, 50)
    cursor2 = fetch2[0]
    it2 = hydrate_iter(fetch2, spec, plan.ops, plan.helpers)
    next(iter(it2))
    it2.close()
    with pytest.raises(Exception, match="closed"):
        cursor2.fetchall()
    it2.close()  # idempotent


def test_iterator_abandoned_generator_closes_cursor(monkeypatch):
    """A suspended iterator() generator closed by GC must close its cursor,
    like stock's cursor_iter finally (RowIter.drop() can't call Python)."""
    import gc

    cursors = []
    chunked = connection.chunked_cursor

    def capture():
        c = chunked()
        cursors.append(c)
        return c

    monkeypatch.setattr(connection, "chunked_cursor", capture)
    Book.objects.bulk_create([Book(title=f"x{i}", pages=i) for i in range(300)])
    gen = Book.objects.iterator(chunk_size=10)
    next(gen)  # pull one row; generator (and cursor) stay live
    del gen
    gc.collect()
    assert cursors
    with pytest.raises(Exception, match="closed"):
        cursors[-1].fetchall()


def test_hydrate_iter_row_error_closes():
    cursor = connection.cursor()
    cursor.execute("SELECT 1, 2")
    sentinel = connection.features.empty_fetchmany_value
    qs = Author.objects.all()
    compiler, _ = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")  # wants 3 cols; rows have 2
    it = hydrate_iter((cursor, 100, sentinel, None), spec, [0] * len(spec.cols), [])
    with pytest.raises(ValueError, match="row has 2 values"):
        next(iter(it))
    with pytest.raises(Exception, match="closed"):
        cursor.fetchall()


class _FakeCursor:
    """fetchmany() yields the given chunks in order, then the sentinel."""

    def __init__(self, *chunks):
        self.chunks = list(chunks)
        self.closed = False

    def fetchmany(self, n):
        return self.chunks.pop(0) if self.chunks else []

    def close(self):
        self.closed = True


def test_row_iter_stops_after_error():
    """A generator that raised is finished. RowIter must not serve the rows it had already
    emitted from the failing chunk on the *next* __next__ call."""
    good = (1, "alice", "nyc")
    bad = (2, "bob")  # too short for Author's 3 columns
    cursor = _FakeCursor([good, good, bad, good])
    qs = Author.objects.all()
    compiler, _ = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    it = hydrate_iter((cursor, 100, [], None), spec, plan.native, plan.helpers)
    with pytest.raises(ValueError, match="row has 2 values"):
        next(it)
    assert cursor.closed
    with pytest.raises(StopIteration):
        next(it)


def test_parsed_plan_is_interchangeable_with_raw_ops():
    qs = Book.objects.order_by("pk")
    compiler, compiled = _compiled(qs)
    spec = flat_spec(compiler, qs, "default")
    plan = conversion_plan(compiler)
    assert len(plan.native) == len(plan.ops)
    assert plan.native is plan.native  # parsed once, then reused
    with stock():
        expected = [state(b) for b in qs]
    for ops in (plan.ops, plan.native):
        fetch = execute_native(compiler, compiled, False, 100)
        assert [state(b) for b in fetch_hydrate(spec, ops, plan.helpers, fetch)] == expected
