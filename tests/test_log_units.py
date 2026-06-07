"""Unit tests for the missing/empty Log_File message (Task 10.3).

These example/edge-case tests pin down Requirement 19.4: when the Log_File
(``logs/bot.log``) does not exist OR is empty when ``/logs`` is requested, the
``/logs`` handler (:func:`bot.logs_command`) replies that no log content is
available.

Two complementary angles are covered:

1. The pure tail reader :func:`bot.read_log_tail` returns an empty list for the
   missing-file and empty-file cases (this is the signal the handler uses to
   detect "no content").
2. The async handler :func:`bot.logs_command` sends a no-content reply when no
   log lines are available. This is exercised two ways:
   - by monkeypatching ``bot.DEFAULT_LOG_DIR`` to a ``tmp_path`` that holds no
     file / an empty file, driving the real ``read_log_tail`` path end-to-end;
   - by monkeypatching ``bot.read_log_tail`` to return ``[]`` directly, so the
     handler's no-content branch is verified independently of file I/O.

Approach (mirrors the other handler unit tests in this suite):
- A fake Telegram ``Update`` exposes ``effective_chat.id`` and an async
  ``effective_message.reply_text`` recorder so replies can be asserted on.
- A known ``Config`` whitelisting the sender chat ID is installed via
  ``set_config`` so the ``require_authorized`` decorator forwards to the body.
- The async handler is driven with ``asyncio.run``.

Requirements: 19.4
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from bot import Config, logs_command, read_log_tail, set_config  # noqa: E402

ALLOWED_CHAT_ID = 42
# Substring that identifies the "no log content" reply (case-insensitive).
NO_CONTENT_MARKER = "no log content"


# ---------------------------------------------------------------------------
# Fakes: a known Config and a minimal Telegram Update.
# ---------------------------------------------------------------------------

def _install_config() -> Config:
    """Install a known configuration whitelisting ``ALLOWED_CHAT_ID``."""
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


def _make_update(chat_id: int = ALLOWED_CHAT_ID):
    """Build a fake authorized Update with a reply recorder."""
    message = FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message,
    )
    return update, message


def _assert_no_content_reply(message: FakeMessage) -> None:
    """Assert exactly one reply was sent and it announces no log content."""
    assert len(message.replies) == 1, "expected a single no-content reply"
    assert NO_CONTENT_MARKER in message.replies[0].lower()


# ---------------------------------------------------------------------------
# read_log_tail: missing / empty file -> empty list (the no-content signal).
# ---------------------------------------------------------------------------

def test_read_log_tail_returns_empty_for_missing_file(tmp_path):
    """A non-existent log file yields no lines (Requirement 19.4)."""
    missing = tmp_path / "bot.log"
    assert not missing.exists()

    assert read_log_tail(missing, 80) == []


def test_read_log_tail_returns_empty_for_empty_file(tmp_path):
    """An empty log file yields no lines (Requirement 19.4)."""
    empty = tmp_path / "bot.log"
    empty.write_text("", encoding="utf-8")
    assert empty.exists()

    assert read_log_tail(empty, 80) == []


# ---------------------------------------------------------------------------
# logs_command driven through the real read_log_tail against a tmp_path.
# ---------------------------------------------------------------------------

def test_logs_command_missing_file_replies_no_content(monkeypatch, tmp_path):
    """When ``logs/bot.log`` is absent, /logs reports no content (Req 19.4)."""
    _install_config()
    # Point the handler's log directory at an empty tmp dir (no bot.log).
    monkeypatch.setattr(bot, "DEFAULT_LOG_DIR", tmp_path)
    assert not (tmp_path / bot.LOG_FILE_NAME).exists()

    update, message = _make_update()
    asyncio.run(logs_command(update, SimpleNamespace(args=[])))

    _assert_no_content_reply(message)


def test_logs_command_empty_file_replies_no_content(monkeypatch, tmp_path):
    """When ``logs/bot.log`` exists but is empty, /logs reports no content."""
    _install_config()
    monkeypatch.setattr(bot, "DEFAULT_LOG_DIR", tmp_path)
    (tmp_path / bot.LOG_FILE_NAME).write_text("", encoding="utf-8")

    update, message = _make_update()
    asyncio.run(logs_command(update, SimpleNamespace(args=[])))

    _assert_no_content_reply(message)


# ---------------------------------------------------------------------------
# logs_command with read_log_tail patched to return [] (no-content branch).
# ---------------------------------------------------------------------------

def test_logs_command_no_content_branch_with_patched_tail(monkeypatch):
    """The handler's no-content branch fires when read_log_tail returns []."""
    _install_config()
    monkeypatch.setattr(bot, "read_log_tail", lambda path, n: [])

    update, message = _make_update()
    asyncio.run(logs_command(update, SimpleNamespace(args=[])))

    _assert_no_content_reply(message)
