"""iterator() fetches in the chunks stock does.

QuerySet._iterator() hands its iterable `chunk_size or 2000`, so a bare iterator() reads 2000 rows
per fetchmany(). The lazy path used GET_ITERATOR_CHUNK_SIZE (100, list()'s size) instead: 20x the
fetches, and on Postgres 20 FETCH round trips through the server-side cursor where stock makes one.
"""

import pytest
from django.db.backends.utils import CursorWrapper
from django.db.models import F

from helpers import stock
from testapp.models import Author, Book

CHAINS = {
    "lazy": lambda: Book.objects.order_by("pk"),
    "lazy-filter": lambda: Book.objects.filter(pages__gte=0).order_by("pk"),
    "fallback": lambda: Author.objects.exclude(books__pages__gt=1).order_by("pk"),
    "realized": lambda: Book.objects.order_by("pk").extra(select={"x": "1"}),
    "f-rhs": lambda: Book.objects.filter(pages__gte=F("id") - 10**6).order_by("pk"),
}


@pytest.fixture(scope="module", autouse=True)
def many_books():
    with stock():
        made = Book.objects.bulk_create([Book(title=f"chunk{i}", pages=i) for i in range(250)])
    yield
    with stock():
        Book.objects.filter(pk__in=[b.pk for b in made]).delete()


@pytest.fixture
def fetch_sizes(monkeypatch):
    sizes = []
    original = CursorWrapper.__getattr__

    def spy(self, attr):
        value = original(self, attr)
        if attr == "fetchmany":
            return lambda size=None: (sizes.append(size), value(size))[1]
        return value

    monkeypatch.setattr(CursorWrapper, "__getattr__", spy)
    return sizes


@pytest.mark.parametrize("chunk_size", [None, 7, 2000])
@pytest.mark.parametrize("name", list(CHAINS))
def test_iterator_fetches_like_stock(fetch_sizes, name, chunk_size):
    def run():
        fetch_sizes.clear()
        rows = [o.pk for o in CHAINS[name]().iterator(chunk_size=chunk_size)]
        return rows, list(fetch_sizes)

    with stock():
        expected = run()
    assert run() == expected  # cold
    assert run() == expected  # warm
