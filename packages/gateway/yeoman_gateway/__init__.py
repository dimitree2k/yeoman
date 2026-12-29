"""yeoman - Policy-first personal AI assistant runtime"""

import logging as _logging

# httpx logs every request URL at INFO, signed media URLs and query keys included.
# litellm used to silence it on import; since 1.115 it no longer does.
for _name in ("httpx", "httpcore"):
    if _logging.getLogger(_name).level == _logging.NOTSET:
        _logging.getLogger(_name).setLevel(_logging.WARNING)
del _name

__version__ = "1.1.0"
__logo__ = "🐈"
