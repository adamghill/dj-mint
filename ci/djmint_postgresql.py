# suite_postgresql + dj_mint installed globally. Copied into the django
# checkout's tests/ directory by the django-suite workflow.
from suite_postgresql import *  # noqa: F401,F403

import dj_mint

dj_mint.install()
