"""Unit tests for authorization side effects (Task 2.3).

These example/edge-case tests complement the property-based test for the
authorization decision (``test_auth_properties.py``, design Property 5). They
cover the specific side effects called out in the design's Testing Strategy:

- Rejection records the sender chat ID to the log (Requirement 2.5): an audit
  log line containing the chat ID is emitted when a request is rejected.
- A missing ``effective_chat`` (unresolvable chat ID) is rejected without
  running the handler body, and an unauthorized reply is still sent
  (Requirement 2.2).

The Telegram ``Update`` is faked with a simple namespace exposing
``effective_chat.id`` and an async ``effective_message.reply_text`` (an
``AsyncMock``). The async ``require_authorized`` decorator is driven with
``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import (  # noqa: E402
    Config,
    require_authorized,
    set_config,
)

LOGGER_NAME = "kiro_telegram_bot"


# ---------------------------------------------------------------------------
# Test helpers: a known configuration and a fake Telegram Update.
# ---------------------------------------------------------------------------

def _install_config(allowed: set[int]) -> Config:
    """Install a known configuration with the given allowed chat-ID set."""
    config = Config(
        bot_token="123:abc",
        allowed_chat_ids=allowed,
        projects={"main": Path.cwd()},
        default_project="main",
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
    )
    set_config(config)
    return config


def _make_update(chat_id: Optional[int]):
    """Build a fake Update.

    When ``chat_id`` is ``None`` the update has no ``effective_chat`` (the
    missing-chat case for Requirement 2.2). Otherwise ``effective_chat.id``
    carries the value. ``effective_message.reply_text`` is an ``AsyncMock`` so
    the reply can be asserted on.
    """
    reply_text = AsyncMock()
    effective_message = SimpleNamespace(reply_text=reply_text)
    effective_chat = None if chat_id is None else SimpleNamespace(id=chat_id)
    update = SimpleNamespace(
        effective_chat=effective_chat,
        effective_message=effective_message,
    )
    return update, reply_text


@dataclass
class _HandlerSpy:
    """Records whether the wrapped handler body was executed."""

    ran: bool = False

    async def __call__(self, update, context) -> None:
        self.ran = True


# ---------------------------------------------------------------------------
# Requirement 2.5: Rejection records the sender chat ID to the log.
# ---------------------------------------------------------------------------

def test_rejection_logs_sender_chat_id(caplog):
    # Allowed set does not include the sender, so the request is rejected.
    _install_config({42})
    sender_id = 999
    update, reply_text = _make_update(sender_id)
    spy = _HandlerSpy()
    wrapped = require_authorized(spy)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        asyncio.run(wrapped(update, context=None))

    # The handler body must not have run on rejection.
    assert spy.ran is False
    # An audit log line containing the sender chat ID must be emitted.
    assert any(
        str(sender_id) in record.getMessage() for record in caplog.records
    ), f"expected an audit log line containing chat ID {sender_id}"
    # The unauthorized reply is sent and includes the chat ID.
    reply_text.assert_awaited_once()
    notice = reply_text.await_args.args[0]
    assert str(sender_id) in notice


# ---------------------------------------------------------------------------
# Requirement 2.2: Missing effective_chat rejects without running the handler.
# ---------------------------------------------------------------------------

def test_missing_effective_chat_rejects_without_running_handler():
    # A non-empty allowed set isolates the rejection cause to the missing chat.
    _install_config({42})
    update, reply_text = _make_update(None)  # no effective_chat
    spy = _HandlerSpy()
    wrapped = require_authorized(spy)

    asyncio.run(wrapped(update, context=None))

    # Handler body never runs when the chat ID cannot be determined.
    assert spy.ran is False
    # An unauthorized reply is still sent to the sender.
    reply_text.assert_awaited_once()


def test_missing_effective_chat_reply_omits_chat_id(caplog):
    # When the chat ID is unknown, neither the reply nor the audit line can
    # carry a concrete ID; the rejection is still logged.
    _install_config({42})
    update, reply_text = _make_update(None)
    spy = _HandlerSpy()
    wrapped = require_authorized(spy)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        asyncio.run(wrapped(update, context=None))

    assert spy.ran is False
    reply_text.assert_awaited_once()
    notice = reply_text.await_args.args[0]
    assert "could not be determined" in notice
    # A rejection audit line is still recorded.
    assert any(
        "unknown chat id" in record.getMessage().lower()
        for record in caplog.records
    )
