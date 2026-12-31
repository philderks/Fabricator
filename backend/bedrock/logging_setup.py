"""Make the bedrock modules' log lines visible in the process output.

Fabricator runs without any root logging configuration, so Python falls back to
its "handler of last resort": everything below ``WARNING`` is dropped and the
few warnings that survive are printed without a timestamp, level or logger name.
That is why the NetherNet watchdog's decisions never showed up in
``journalctl -u fabricator`` — which is exactly the information needed to tell a
transient rate limit from a dead transport.

This attaches one stream handler to the ``backend.bedrock`` namespace only. The
rest of the application keeps its current (silent) behaviour, and nothing here
touches the root logger. Set ``FABRICATOR_BEDROCK_LOG=0`` to opt out.

Credentials never reach these records: the playit client logs only status codes
and the token is never passed to a logger.
"""
from __future__ import annotations

import logging
import os

_HANDLER_ATTR = "_fabricator_bedrock"
_DISABLED_ENV = "FABRICATOR_BEDROCK_LOG"
_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def configure() -> None:
    """Attach the bedrock log handler once. Safe to call repeatedly."""
    if os.environ.get(_DISABLED_ENV) == "0":
        return

    logger = logging.getLogger("backend.bedrock")
    if any(getattr(handler, _HANDLER_ATTR, False) for handler in logger.handlers):
        return

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_FORMAT, "%Y-%m-%d %H:%M:%S"))
    setattr(handler, _HANDLER_ATTR, True)
    logger.addHandler(handler)
    # INFO covers the lifecycle lines (tunnel created, registration healthy,
    # watchdog disabled); the handler is ours, so nothing else gets noisier.
    logger.setLevel(logging.INFO)
