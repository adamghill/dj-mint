class IneligibleError(Exception):
    """A queryset (or a model in its select_related() tree) can't take the fast path.

    The iterables catch it and fall back to stock Django; serialize() lets it
    propagate, since there's no stock equivalent to fall back to.
    """
