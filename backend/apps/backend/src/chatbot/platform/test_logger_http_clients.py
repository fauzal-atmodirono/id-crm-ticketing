"""HTTP client libraries never log at DEBUG, whatever `debug` is.

Proton runs with `debug` on (the default), so the root logger is DEBUG and
httpcore printed every response's headers -- Chatwoot `access-token`,
`authorization: Bearer ...` and session cookies -- into the container log in
plain text (found 10 Dec). Those loggers are pinned to WARNING so no credential
travels through a log line, while our own debug logging is unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from chatbot.platform.logger import configure_logging

_HTTP_LOGGERS = ("httpcore", "httpcore.http11", "httpcore.connection", "hpack", "urllib3")


@pytest.fixture(autouse=True)
def _fresh_process_logging() -> Iterator[None]:
    """Restore the root logger and the pinned levels after each test."""
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    levels = {n: logging.getLogger(n).level for n in _HTTP_LOGGERS}
    disabled = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    root.setLevel(logging.WARNING)
    for n in _HTTP_LOGGERS:
        logging.getLogger(n).setLevel(logging.NOTSET)
    yield
    logging.disable(disabled)
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    for n, lvl in levels.items():
        logging.getLogger(n).setLevel(lvl)


def _configure_as_fresh_process(debug: bool) -> None:
    # pytest re-adds its capture handlers to the root between fixture setup and
    # the test body; with any root handler present `basicConfig` is a no-op and
    # the test would pass without testing anything.
    logging.getLogger().handlers.clear()
    configure_logging(debug)


@pytest.mark.parametrize("debug", [True, False])
@pytest.mark.parametrize("name", _HTTP_LOGGERS)
def test_http_client_loggers_never_emit_debug(debug: bool, name: str) -> None:
    _configure_as_fresh_process(debug)
    assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
    assert not logging.getLogger(name).isEnabledFor(logging.INFO)


def test_our_own_debug_logging_is_unchanged() -> None:
    _configure_as_fresh_process(True)
    assert logging.getLogger("chatbot.anything").isEnabledFor(logging.DEBUG)
