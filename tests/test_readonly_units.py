"""Unit tests for fixed-argument read-only commands (Task 8.2).

These example/edge-case tests complement the property-based tests by pinning
down the concrete argument list each fixed-argument read-only handler builds
and verifying that the captured Kiro output is relayed back to the user. They
target the handlers implemented in Task 8.1 (design "Command handlers" table
and Testing Strategy -> "Fixed-argument commands ... build the expected
argument list and relay output, using a mocked executor").

Approach (per the design's Testing Strategy):
- ``bot.run_kiro`` is monkeypatched with an ``AsyncMock`` that records the
  ``kiro_args`` it was called with and returns a known ``ExecResult``. The real
  subprocess executor is therefore never invoked.
- A fake Telegram ``Update`` exposes ``effective_chat.id`` and an async
  ``effective_message.reply_text`` recorder so replies can be asserted on.
- A fake context carries ``.args`` (the whitespace-split command arguments).
- A known ``Config`` is installed via ``set_config`` so ``get_project_dir`` /
  ``get_state`` resolve a whitelisted working directory.
- The async handlers are driven with ``asyncio.run``.

Covered commands and expected argument lists (design table / Requirements):
- ``/whoami``            -> ``["whoami"]``                                  (5.1, 5.2)
- ``/sessions``          -> ``["chat", "--list-sessions"]``                 (10.1)
- ``/delete_session id`` -> ``["chat", "--delete-session", id]``            (10.3)
- ``/models``            -> ``["chat", "--list-models", "--format", "json"]`` (11.1)
- ``/settings``          -> ``["settings", "list", "--format", "json-pretty"]`` (11.2)
- ``/agents``            -> ``["agent", "list"]``                           (11.3)
- ``/translate <instr>`` -> ``["translate", instr]``                        (12.2)
- ``/doctor``            -> ``["doctor", "--all"]``                         (13.1)
- ``/diagnostic``        -> ``["diagnostic", "--force"]``                   (13.2)

Missing-argument cases (usage reply, executor NOT invoked):
- ``/delete_session`` without an id (10.3)
- ``/translate`` without an instruction (12.2)
"""

from __future__ import annotations

import asyncio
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
    ExecResult,
    agents_command,
    delete_session_command,
    diagnostic_command,
    doctor_command,
    models_command,
    sessions_command,
    set_config,
    settings_command,
    translate_command,
    whoami_command,
)

ALLOWED_CHAT_ID = 42
# A known result the mocked executor returns so we can assert it is relayed.
KNOWN_OUTPUT = "kiro says hello"
KNOWN_EXIT_CODE = 0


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


def _make_update(chat_id: int = ALLOWED_CHAT_ID):
    """Build a fake authorized Update with a reply recorder."""
    message = FakeMessage()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message,
    )
    return update, message


def _make_context(args: Optional[list[str]] = None):
    """Build a fake context exposing ``.args`` like python-telegram-bot does."""
    return SimpleNamespace(args=list(args or []))


@pytest.fixture
def mocked_run_kiro(monkeypatch):
    """Patch ``bot.run_kiro`` with an AsyncMock returning a known ExecResult.

    The mock records every call so the test can assert on the ``kiro_args`` the
    handler built. The real subprocess executor is never invoked.
    """
    _install_config()
    mock = AsyncMock(
        return_value=ExecResult(exit_code=KNOWN_EXIT_CODE, output=KNOWN_OUTPUT)
    )
    monkeypatch.setattr(bot, "run_kiro", mock)
    return mock


def _captured_kiro_args(mock: AsyncMock) -> list[str]:
    """Return the ``kiro_args`` (first positional arg) of the single call."""
    mock.assert_awaited_once()
    return mock.await_args.args[0]


def _assert_output_relayed(message: FakeMessage) -> None:
    """Assert the known ExecResult output and exit code were relayed."""
    assert message.replies, "expected the captured output to be relayed"
    combined = "\n".join(message.replies)
    assert KNOWN_OUTPUT in combined
    assert str(KNOWN_EXIT_CODE) in combined


# ---------------------------------------------------------------------------
# Fixed-argument commands that take no arguments.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "handler, expected_args",
    [
        (whoami_command, ["whoami"]),                                  # 5.1, 5.2
        (sessions_command, ["chat", "--list-sessions"]),               # 10.1
        (models_command, ["chat", "--list-models", "--format", "json"]),  # 11.1
        (settings_command, ["settings", "list", "--format", "json-pretty"]),  # 11.2
        (agents_command, ["agent", "list"]),                           # 11.3
        (doctor_command, ["doctor", "--all"]),                         # 13.1
        (diagnostic_command, ["diagnostic", "--force"]),               # 13.2
    ],
)
def test_fixed_arg_command_builds_expected_args_and_relays_output(
    mocked_run_kiro, handler, expected_args
):
    """Each no-argument command builds the expected Kiro arg list and relays output."""
    update, message = _make_update()
    context = _make_context()

    asyncio.run(handler(update, context))

    assert _captured_kiro_args(mocked_run_kiro) == expected_args
    _assert_output_relayed(message)


# ---------------------------------------------------------------------------
# /delete_session: requires a session id (Requirement 10.3).
# ---------------------------------------------------------------------------

def test_delete_session_with_id_builds_expected_args(mocked_run_kiro):
    update, message = _make_update()
    context = _make_context(["sess-123"])

    asyncio.run(delete_session_command(update, context))

    assert _captured_kiro_args(mocked_run_kiro) == [
        "chat",
        "--delete-session",
        "sess-123",
    ]
    _assert_output_relayed(message)


def test_delete_session_without_id_replies_usage_and_does_not_invoke(mocked_run_kiro):
    update, message = _make_update()
    context = _make_context([])  # no session id

    asyncio.run(delete_session_command(update, context))

    # Executor must NOT be called.
    mocked_run_kiro.assert_not_awaited()
    # A usage-format reply is sent.
    assert len(message.replies) == 1
    assert message.replies[0].startswith("Format: /delete_session")


# ---------------------------------------------------------------------------
# /translate: requires an instruction (Requirement 12.2).
# ---------------------------------------------------------------------------

def test_translate_with_instruction_builds_expected_args(mocked_run_kiro):
    update, message = _make_update()
    # python-telegram-bot splits the instruction into whitespace-separated args.
    context = _make_context(["list", "all", "files"])

    asyncio.run(translate_command(update, context))

    assert _captured_kiro_args(mocked_run_kiro) == ["translate", "list all files"]
    _assert_output_relayed(message)


def test_translate_without_instruction_replies_usage_and_does_not_invoke(
    mocked_run_kiro,
):
    update, message = _make_update()
    context = _make_context([])  # no instruction

    asyncio.run(translate_command(update, context))

    mocked_run_kiro.assert_not_awaited()
    assert len(message.replies) == 1
    assert message.replies[0].startswith("Format: /translate")
