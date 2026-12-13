"""`dj_mint.stats()`: a snapshot of the caches, for deciding whether the fast path is working.

Reads only container sizes, so it adds nothing to the query path. It does not count hits: a
counter on every query would cost more than it tells you.
"""

from .cache import LEFT_TO_DJANGO, SHAPE_CACHE


def stats():
    """Sizes of the process-wide caches.

    shapes:            compiled statements cached (one per distinct query structure)
    shapes_fallback:   shapes proven unsafe to cache; Django serves these every time
    lazy_fallback:     lazy chains whose recorded shape disagreed with Django's; Django serves
                       these every time. A large or growing number means the lazy layer is not
                       helping for your queries
    memos:             value-keyed lazy memos (bounded; see `dj_mint.cache.set_limits`)
    """
    from . import lazy

    memos = sum(
        len(c)
        for c in (
            lazy._LEAF_MEMO,
            lazy._VFIELD_MEMO,
            lazy._ANN_CHECK,
            lazy._BUILD_MEMO,
            lazy._BUILD_SEEN,
            lazy._ANN_PARAMS_MEMO,
            lazy._PARAMS_MEMO,
            lazy._DETAIL_MEMO,
            lazy._PREFIX_MEMO,
        )
    )
    entries = list(SHAPE_CACHE.values())
    return {
        "shapes": len(entries),
        "shapes_fallback": sum(1 for e in entries if e is LEFT_TO_DJANGO),
        "lazy_fallback": len(lazy._LAZY_LEFT),
        "memos": memos,
    }
