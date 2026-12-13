"""The process-wide shape cache.

Entries are keyed by (model, db, shape) and hold compiled SQL + the compiler that produced it
(or the `LEFT_TO_DJANGO` marker for shapes whose re-derived params ever disagreed with
Django's own). It is deliberately a plain dict subclass: reads (`.get`) stay at C speed, and
only writes go through `put()`, which bounds the size.

Eviction drops the oldest tenth rather than clearing everything: a full clear makes every
hot shape recompile and re-verify at once, a latency spike exactly when the cache is busiest.
"""

import threading
import weakref
from itertools import islice

from django.core.signals import setting_changed

LEFT_TO_DJANGO = "left to django"
MAX_SHAPES = 2000


# Every ShapeCache, so set_limits() can resize them. `kind` is "shapes" (compiled SQL entries,
# which hold no request values) or "memos" (value-keyed memos: see set_limits()).
_REGISTRY = []  # weakref.ref(ShapeCache)


def _live_caches():
    return [c for ref in _REGISTRY if (c := ref()) is not None]


class ShapeCache(dict):
    __slots__ = ("__weakref__", "kind", "lock", "maxsize")

    def __init__(self, maxsize=MAX_SHAPES, kind="memos"):
        super().__init__()
        self.maxsize = maxsize
        self.kind = kind
        # Writers only: reads are plain dict lookups. Eviction iterates the dict, which raises
        # RuntimeError if another thread inserts meanwhile, so it must not interleave with puts.
        self.lock = threading.Lock()
        _REGISTRY.append(weakref.ref(self))

    def put(self, key, value):
        """Store `value`, first evicting the oldest ~10% if the cache is full."""
        if self.maxsize <= 0:
            return
        with self.lock:
            if len(self) >= self.maxsize and key not in self:
                for old in list(islice(self, max(1, self.maxsize // 10))):
                    del self[old]
            self[key] = value

    def put_if_absent(self, key, value):
        if key not in self:
            self.put(key, value)


SHAPE_CACHE = ShapeCache(kind="shapes")


class SeenSet(ShapeCache):
    """Second-sight admission: a key is cached the second time it is seen, not the first.

    Filling an entry (compile, verify params, detach the compiler) costs more than stock's own
    compile, so a shape used once - a new pagination offset, a one-off report, more distinct
    shapes than the cache holds - would run slower than stock and push a hot entry out. The first
    sight only records the key (keys only, bounded like every cache) and runs the plain path."""

    __slots__ = ("active",)

    def __init__(self, kind="memos"):
        super().__init__(kind=kind)
        self.active = True

    def first_sight(self, key):
        """True, and remember `key`, when admission is on and `key` is new. A set that can't
        remember (set_limits(...=0)) doesn't gate: it would turn every use into a first one."""
        if not self.active or self.maxsize <= 0 or key in self:
            return False
        self.put(key, True)
        return True


SHAPE_SEEN = SeenSet(kind="shapes")


def set_admission(second_sight=True):
    """Cache a shape on its second use (the default) or its first. First-use admission makes a
    query's first run fill the caches (tests of the cache mechanics want that); every one-off
    shape then pays the fill cost, which is slower than stock."""
    for cache in _live_caches():
        if isinstance(cache, SeenSet):
            cache.active = second_sight
            with cache.lock:
                cache.clear()


def set_limits(shapes=None, memos=None):
    """Resize the process-wide caches (entries beyond a new smaller limit are evicted at once,
    oldest first).

    shapes: compiled-SQL entries. They hold compiler *layouts* only - detach_compiler() strips
        every request value - so this is purely a memory/speed trade-off.
    memos: the value-keyed memos in lazy.py (prepared params per exact filter value, built
        annotation shapes per annotation expression). These map *content* to results, so each
        entry keeps the filter value / annotation literal it was computed for. They are bounded
        (oldest evicted first) but not value-free: lower this, or set 0 to disable the lazy
        layer's memoization, if request data must not linger in process memory.
    """
    for cache in _live_caches():
        limit = shapes if cache.kind == "shapes" else memos
        if limit is not None:
            cache.maxsize = limit
            with cache.lock:
                while len(cache) > max(limit, 0):  # shrink now, oldest first
                    del cache[next(iter(cache))]


def _forget_shapes(**_details):
    """Drop every cached statement when test settings change: SQL or field
    preparation can change with them."""
    SHAPE_CACHE.clear()
    SHAPE_SEEN.clear()


setting_changed.connect(_forget_shapes, dispatch_uid="dj_mint.cache")
