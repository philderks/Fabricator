"""Tests for the bedrock log handler.

The app has no root logging config, so without this handler every INFO line
from the crossplay modules disappears. The important properties are that it is
idempotent (imports happen from several places), scoped to ``backend.bedrock``
only, and opt-out-able.
"""
from __future__ import annotations

import logging

from backend.bedrock import logging_setup


def _bedrock_handlers():
    return [
        handler
        for handler in logging.getLogger("backend.bedrock").handlers
        if getattr(handler, logging_setup._HANDLER_ATTR, False)
    ]


def test_configure_is_idempotent():
    before = len(_bedrock_handlers())
    logging_setup.configure()
    logging_setup.configure()
    assert len(_bedrock_handlers()) == max(before, 1)


def test_configure_can_be_disabled(monkeypatch):
    logger = logging.getLogger("backend.bedrock")
    saved = _bedrock_handlers()
    for handler in saved:
        logger.removeHandler(handler)
    monkeypatch.setenv(logging_setup._DISABLED_ENV, "0")
    try:
        logging_setup.configure()

        assert _bedrock_handlers() == []
    finally:
        # Leave the shared logger as the other tests expect it.
        for handler in saved:
            logger.addHandler(handler)


def test_info_from_a_submodule_reaches_the_handler(caplog):
    # The package import (backend.bedrock.*) already configured the handler, so
    # INFO must not be filtered before it reaches a handler.
    assert logging.getLogger("backend.bedrock").isEnabledFor(logging.INFO)
    assert logging.getLogger("backend.bedrock.watchdog").isEnabledFor(logging.INFO)


def test_handler_is_scoped_to_the_bedrock_namespace():
    assert _bedrock_handlers()
    assert not any(
        getattr(handler, logging_setup._HANDLER_ATTR, False)
        for handler in logging.getLogger("backend.server").handlers
    )
