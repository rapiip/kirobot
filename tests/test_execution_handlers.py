"""Unit tests for the execution command handlers (Task 7.1).

These example/edge-case tests cover the behavior of ``/run``, ``/runtrusted``,
``/runtools``, and ``/resume`` (Requirements 6-9, plus the per-user
concurrency guard 15.4):

- Blank/malformed input replies with the usage format and does NOT invoke
  Kiro_CLI (Requirements 6.2, 7.3, 8.2, 9.2).
- A running Task rejects a second execution and directs the user to
  ``/queue``/``/cancel`` without invoking Kiro_CLI (Requirements 6.3, 7.4,
  8.3, 9.3, 15.4).
- A valid invocation builds the expected argument list, runs it as a tracked
  task recorded on ``state.current_task`` (cleared afterwards), and relays the
  result with its exit code (Requirements 6.1/6.4/6.5, 7.1/7.5, 8.1/8.4/8.5,
  9.1/9.4).
- ``/runtrusted`` sends the full-trust warning before the result
  (Requirement 7.2).
- A :class:`CommandTimeout` produces a timeout notice with the duration
  (Requirements 6.6, 8.6).

The executor (:func:`bot.run_kiro`) is mocked so no real subprocess runs, and
the Telegram ``Update``/``context`` are faked with simple namespaces.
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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from bot import (  # noqa: E402
    CommandTimeout,
    Config,
    ExecResult,
    resume_command,
    run_command,
    runtools_command,
    runtrusted_command,
    set_config,
)

CHAT_ID = 42


def _install_config() -> Config:
    config = Config(
        bot_token="123:abc",
        allowed_chat_ids={CHAT_ID},
        projects={"main": Path.cwd()},
        default_project="main",
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
    )
    set_config(config)
    return config


def _make_update():
    reply_text = AsyncMock()
    effective_message = SimpleNamespace(reply_text=reply_text)
    effective_chat = SimpleNamespace(id=CHAT_ID)
    update = SimpleNamespace(
        effective_chat=effective_chat,
        effective_message=effective_message,
    )
    return update, reply_text


def _make_context(arg_text: str):
    """Build a fake context with whitespace-split args like the framework."""
    args = arg_text.split(" ") if arg_text else []
    return SimpleNamespace(args=args)


@pytest.fixture(autouse=True)
def _reset_state():
    _install_config()
    # Clear any per-chat state left over from another test.
    bot._user_states.clear()
    yield
    bot._user_states.clear()


# ---------------------------------------------------------------------------
# Valid invocations build the expected arg list and relay output.
# ---------------------------------------------------------------------------

def test_run_invokes_with_expected_args(monkeypatch):
    captured = {}

    async def fake_run_kiro(kiro_args, cwd, timeout):
        captured["args"] = kiro_args
        captured["cwd"] = cwd
        return ExecResult(exit_code=0, output="hello")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    asyncio.run(run_command(update, _make_context("write a poem about cats")))

    assert captured["args"] == [
        "chat", "--no-interactive", "--wrap", "never",
        "write a poem about cats",
    ]
    # The result (with exit code) is relayed to the user.
    reply_text.assert_awaited()
    assert "hello" in reply_text.await_args.args[0]
    # The tracked task is cleared after completion.
    assert bot.get_state(CHAT_ID).current_task is None


def test_runtrusted_warns_before_result(monkeypatch):
    order = []

    async def fake_run_kiro(kiro_args, cwd, timeout):
        order.append(("run", kiro_args))
        return ExecResult(exit_code=0, output="done")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    # Record the sequence of replies relative to the run.
    async def recording_reply(text):
        order.append(("reply", text))

    reply_text.side_effect = recording_reply

    asyncio.run(runtrusted_command(update, _make_context("do the thing")))

    # The full-trust warning is sent before the run produces a result.
    assert order[0][0] == "reply"
    assert "trust" in order[0][1].lower()
    assert ("run", [
        "chat", "--no-interactive", "--trust-all-tools",
        "--wrap", "never", "do the thing",
    ]) in order


def test_runtools_parses_pipe_and_builds_args(monkeypatch):
    captured = {}

    async def fake_run_kiro(kiro_args, cwd, timeout):
        captured["args"] = kiro_args
        return ExecResult(exit_code=0, output="ok")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, _ = _make_update()

    asyncio.run(
        runtools_command(
            update, _make_context("fs_read,fs_write | read the file | now")
        )
    )

    # Split on the FIRST pipe only; the prompt keeps its internal '|'.
    assert captured["args"] == [
        "chat", "--no-interactive", "--trust-tools", "fs_read,fs_write",
        "--wrap", "never", "read the file | now",
    ]


def test_resume_parses_pipe_and_builds_args(monkeypatch):
    captured = {}

    async def fake_run_kiro(kiro_args, cwd, timeout):
        captured["args"] = kiro_args
        return ExecResult(exit_code=0, output="ok")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, _ = _make_update()

    asyncio.run(
        resume_command(update, _make_context("sess-123 | continue please"))
    )

    assert captured["args"] == [
        "chat", "--no-interactive", "--resume-id", "sess-123",
        "--wrap", "never", "continue please",
    ]


# ---------------------------------------------------------------------------
# Blank / malformed input -> usage reply, no invocation.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "handler, arg_text, expected_fragment",
    [
        (run_command, "   ", "Format: /run <prompt>"),
        (runtrusted_command, "", "Format: /runtrusted <prompt>"),
        (runtools_command, "no pipe here", "Format: /runtools"),
        (runtools_command, " | only prompt", "Format: /runtools"),
        (runtools_command, "tools | ", "Format: /runtools"),
        (resume_command, "no pipe", "Format: /resume"),
        (resume_command, "sess | ", "Format: /resume"),
        (resume_command, " | prompt", "Format: /resume"),
    ],
)
def test_blank_or_malformed_input_replies_usage(
    monkeypatch, handler, arg_text, expected_fragment
):
    invoked = {"called": False}

    async def fake_run_kiro(*a, **k):
        invoked["called"] = True
        return ExecResult(exit_code=0, output="")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    asyncio.run(handler(update, _make_context(arg_text)))

    assert invoked["called"] is False
    reply_text.assert_awaited_once()
    assert expected_fragment in reply_text.await_args.args[0]


# ---------------------------------------------------------------------------
# Concurrency guard: a running task rejects a second execution.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "handler, arg_text",
    [
        (run_command, "prompt"),
        (runtrusted_command, "prompt"),
        (runtools_command, "fs_read | prompt"),
        (resume_command, "sess | prompt"),
    ],
)
def test_running_task_rejects_second_execution(monkeypatch, handler, arg_text):
    invoked = {"called": False}

    async def fake_run_kiro(*a, **k):
        invoked["called"] = True
        return ExecResult(exit_code=0, output="")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    async def scenario():
        # Install a not-done task as the current task to simulate a busy chat.
        async def _block():
            await asyncio.sleep(10)

        running = asyncio.ensure_future(_block())
        bot.get_state(CHAT_ID).current_task = running
        try:
            await handler(update, _make_context(arg_text))
        finally:
            running.cancel()

    asyncio.run(scenario())

    # No new invocation started; the user is directed to /queue or /cancel.
    assert invoked["called"] is False
    reply_text.assert_awaited_once()
    notice = reply_text.await_args.args[0]
    assert "/queue" in notice and "/cancel" in notice


# ---------------------------------------------------------------------------
# Non-zero exit code surfaces the code with the output.
# ---------------------------------------------------------------------------

def test_nonzero_exit_code_is_surfaced(monkeypatch):
    async def fake_run_kiro(kiro_args, cwd, timeout):
        return ExecResult(exit_code=3, output="boom")

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    asyncio.run(run_command(update, _make_context("do it")))

    reply_text.assert_awaited()
    relayed = reply_text.await_args.args[0]
    assert "3" in relayed and "boom" in relayed


# ---------------------------------------------------------------------------
# Timeout -> notice with the duration; task reference cleared.
# ---------------------------------------------------------------------------

def test_timeout_replies_with_duration(monkeypatch):
    async def fake_run_kiro(kiro_args, cwd, timeout):
        raise CommandTimeout(300)

    monkeypatch.setattr(bot, "run_kiro", fake_run_kiro)
    update, reply_text = _make_update()

    asyncio.run(run_command(update, _make_context("slow task")))

    reply_text.assert_awaited()
    notice = reply_text.await_args.args[0]
    assert "300" in notice and "timed out" in notice.lower()
    # The lock is released even on timeout.
    assert bot.get_state(CHAT_ID).current_task is None
