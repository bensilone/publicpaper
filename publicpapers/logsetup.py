"""Send application logs to stderr so Cloud Run keeps them.

Uvicorn's default configuration leaves the publicpapers logger at NOTSET,
and the root logger does not emit INFO. A handler on this logger writes
INFO and WARNING to stderr, which Cloud Logging collects.
"""

from __future__ import annotations

import logging
import sys


def configure_logging() -> None:
    log = logging.getLogger("publicpapers")
    log.setLevel(logging.INFO)
    if not any(isinstance(handler, logging.StreamHandler) for handler in log.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        log.addHandler(handler)
