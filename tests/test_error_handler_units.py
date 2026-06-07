"""Unit tests for global error handling (Task 11.2).

These example/edge-case tests pin down the behaviour of the global
``error_handler`` (registered via ``add_error_handler``) and the descriptive
error reply path that the Kiro command handlers use when an invocation fails.
They target the implementation wired in Task 11.1 (design "Error Handling ->
Global error handler") against Requirements 20.1, 20.2, and 20.3:

- 20.1: an unhandled exception raised during command processing is caught by
  the global handler, logged, and the bot keeps running (the handler does not
  re-raise); the user receives the generic ``ERROR_NOTICE``.
- 20.2: when a Kiro_CLI invocation raises an error, the handler replies with a
  message describing the failure.
- 20.3: the global handler never raises, even in adverse conditions (no update,
  no effective_message, or a ``reply_text`` that itself raises).

Approach (mirrors the sibling read-only unit tests):
- A fake Telegram ``Update`` exposes ``effective_chat.id`` and an async
  ``effective_message.reply_text`` recorder so replies can be asserted on.
- A fake context exposes ``.error`` (as python-telegram-bot does) for the
  global handler, and ``.args`` for the command handlers.
- A known ``Config`` is installed via ``set_config`` so ``get_project_dir`` /
  ``get_state`` resolve a whitelisted working directory.
- ``bot.run_kiro`` is monkeypatched to raise so the real subprocess executor is
  never invoked.
- The async handlers are driven with ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from bot import (  # noqa: E402
    Config,
    ERROR_NOTICE,
    error_handler,
    run_command,
    set_config,
    whoami_command,
)

ALLOWED_CHAT_ID = 42


# ---------------------------------------------------------------------------
# Fakes: a known Config and a minimal Telegram Update/context.
# ---------------------------------------------------------------------------

def _install_config() -> Config:
    """Install a known configuration whitelisting ``ALLOWED_CHAT_ID``.

    ``projects`` maps the default alias to the current working directory, which
    always exists, so ``get_project_dir`` resolves a real whitelisted path.
    """
    config = Config(
        bot_token="123:abc",
        allowed_chat_ids={ALLOWED_CHAT_ID},
        projects={"main": Path.cwd()},
        default_project="main",
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
    )
    set_config(config)
    return config


class FakeMessage:
    """Records the texts passed to ``reply_text`` (an async coroutine)."""

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


class RaisingMessage:
    """A message whose ``reply_text`` always raises, to exercise the defensive
    swallow in ``error_handler`` (Requirement 20.3)."""

    async def reply_text(self, text: str) -> None:
        raise RuntimeError("telegram send failed")


def _make_update(chat_id: int = ALLOWED_CHAT_ID):
    """Build a fake authorized Update with a reply recorder."""
    message = FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message,
    )
    return update, message


def _make_context(args: Optional[list[str]] = None, error: object = None):
    """Build a fake context exposing ``.args`` and ``.error`` like PTB does."""
    return SimpleNamespace(args=list(args or []), error=error)


# ---------------------------------------------------------------------------
# Requirement 20.1: an exception escaping a handler is caught, logged, the
# bot continues, and the user receives the generic ERROR_NOTICE.
# ---------------------------------------------------------------------------

def test_error_handler_logs_and_replies_notice_without_raising(caplog):
    """A raised exception on ``context.error`` is logged and ERROR_NOTICE is
    relayed; error_handler returns normally (never re-raises). (Req 20.1)"""
    update, message = _make_update()
    boom = ValueError("handler exploded")
    context = _make_context(error=boom)

    with caplog.at_level(logging.ERROR, logger="kiro_telegram_bot"):
        # Must not raise.
        asyncio.run(error_handler(update, context))

    # The error was logged (Requirement 20.1 / 19.2).
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
    assert any("handler exploded" in record.getMessage() for record in caplog.records)

    # The user received exactly the generic error notice.
    assert message.replies == [ERROR_NOTICE]


def test_error_handler_logs_even_when_error_absent(caplog):
    """When ``context.error`` is None the handler still logs and still replies
    the notice, without raising. (Req 20.1)"""
    update, message = _make_update()
    context = _make_context(error=None)

    with caplog.at_level(logging.ERROR, logger="kiro_telegram_bot"):
        asyncio.run(error_handler(update, context))

    assert any(record.levelno >= logging.ERROR for record in caplog.records)
    assert message.replies == [ERROR_NOTICE]


# ---------------------------------------------------------------------------
# Requirement 20.3: error_handler never raises, even in adverse conditions.
# ---------------------------------------------------------------------------

def test_error_handler_with_no_update_does_not_raise():
    """update=None must not cause error_handler to raise. (Req 20.3)"""
    context = _make_context(error=RuntimeError("boom"))
    # Should simply return without propagating.
    assert asyncio.run(error_handler(None, context)) is None


def test_error_handler_with_no_effective_message_does_not_raise():
    """An update whose effective_message is None must not raise and must send
    no reply (nothing to reply to). (Req 20.3)"""
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=ALLOWED_CHAT_ID),
        effective_message=None,
    )
    context = _make_context(error=RuntimeError("boom"))
    assert asyncio.run(error_handler(update, context)) is None


def test_error_handler_swallows_reply_text_failure():
    """If ``reply_text`` itself raises, error_handler must swallow it and
    return without propagating. (Req 20.3)"""
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=ALLOWED_CHAT_ID),
        effective_message=RaisingMessage(),
    )
    context = _make_context(error=RuntimeError("boom"))
    # Must not raise despite reply_text raising.
    assert asyncio.run(error_handler(update, context)) is None


def test_error_handler_with_no_context_does_not_raise(caplog):
    """A missing/None context (no ``.error`` attribute access target) must not
    cause error_handler to raise. (Req 20.3)"""
    update, message = _make_update()
    with caplog.at_level(logging.ERROR, logger="kiro_telegram_bot"):
        assert asyncio.run(error_handler(update, None)) is None
    # The notice is still attempted since the update/message are valid.
    assert message.replies == [ERROR_NOTICE]


# ---------------------------------------------------------------------------
# Requirement 20.2: Kiro invocation errors reply with a description.
# ---------------------------------------------------------------------------

def test_readonly_handler_replies_descriptive_error_on_kiro_failure(monkeypatch):
    """A read-only handler whose ``run_kiro`` raises replies with a descriptive
    error message and does not propagate the exception. (Req 20.2)"""
    _install_config()
    failure = RuntimeError("kiro invocation blew up")
    monkeypatch.setattr(bot, "run_kiro", AsyncMock(side_effect=failure))

    update, message = _make_update()
    context = _make_context()

    # Must not raise; the failure is relayed to the user instead.
    asyncio.run(whoami_command(update, context))

    assert len(message.replies) == 1
    reply = message.replies[0]
    # The reply names the command and describes the failure (Req 20.2).
    assert "/whoami" in reply
    assert "kiro invocation blew up" in reply


def test_execution_handler_replies_descriptive_error_on_kiro_failure(monkeypatch):
    """An execution handler (``/run``) whose ``run_kiro`` raises replies with a
    descriptive error message and does not propagate the exception. (Req 20.2)"""
    _install_config()
    failure = RuntimeError("execution failed hard")
    monkeypatch.setattr(bot, "run_kiro", AsyncMock(side_effect=failure))

    update, message = _make_update()
    context = _make_context(["do", "something"])

    asyncio.run(run_command(update, context))

    assert len(message.replies) == 1
    reply = message.replies[0]
    assert "/run" in reply
    assert "execution failed hard" in reply
