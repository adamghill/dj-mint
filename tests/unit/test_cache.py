"""ShapeCache: a bounded dict that evicts the oldest tenth instead of clearing everything."""

from dj_mint.cache import SHAPE_CACHE, ShapeCache


def test_put_evicts_oldest_tenth_not_everything():
    cache = ShapeCache(maxsize=20)
    for i in range(20):
        cache.put(i, i)
    assert len(cache) == 20
    cache.put(20, 20)  # full: drops keys 0 and 1 (10% of 20), adds 20
    assert len(cache) == 19
    assert 0 not in cache and 1 not in cache
    assert all(i in cache for i in range(2, 21))


def test_overwriting_an_existing_key_never_evicts():
    cache = ShapeCache(maxsize=3)
    for i in range(3):
        cache.put(i, i)
    cache.put(1, "new")
    assert dict(cache) == {0: 0, 1: "new", 2: 2}


def test_put_if_absent_keeps_the_first_value():
    cache = ShapeCache()
    cache.put_if_absent("k", 1)
    cache.put_if_absent("k", 2)
    assert cache["k"] == 1


def test_size_stays_bounded_under_churn():
    cache = ShapeCache(maxsize=50)
    for i in range(5000):
        cache.put(i, i)
        assert len(cache) <= 50
    assert 4999 in cache  # the newest survive


def test_global_cache_is_a_shape_cache():
    assert isinstance(SHAPE_CACHE, ShapeCache)


def test_same_values_compares_state_for_identity_equal_objects():
    """psycopg's Jsonb has no __eq__: Jsonb(7) != Jsonb(7). The verifier must still see two
    wrappers around the same value as the same param (or JSON lookups never cache on Postgres)."""
    from dj_mint.shape import same_values

    class Wrapper:  # identity equality, like psycopg.types.json.Jsonb
        __slots__ = ("obj", "dumps")

        def __init__(self, obj):
            self.obj, self.dumps = obj, repr

    class Plain:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    assert Wrapper(7) != Wrapper(7)
    assert same_values(["k", Wrapper(7)], ["k", Wrapper(7)])
    assert not same_values([Wrapper(7)], [Wrapper(8)])
    assert same_values([Plain(a=1)], [Plain(a=1)])
    assert not same_values([Plain(a=1)], [Plain(a=2)])
    assert not same_values([Plain()], [Plain()])  # nothing to compare: not provably equal
    assert not same_values([1], [True]) and not same_values([1], [1.0])  # still type-exact
