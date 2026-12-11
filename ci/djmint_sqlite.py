# Django test-suite settings: test_sqlite + dj_mint installed globally.
# Copied into the django checkout's tests/ directory by the django-suite
# workflow; test_sqlite ships with the suite itself.
from test_sqlite import *  # noqa: F401,F403

import dj_mint

dj_mint.install()
