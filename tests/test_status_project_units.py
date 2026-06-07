"""Unit tests for status, project, and task commands (Task 9.2).

These example/edge-case tests target the non-Kiro state handlers implemented in
Task 9.1 (design "Command handlers" table and Testing Strategy -> "Unit tests"):
``/start``, ``/help``, ``/status``, ``/projects``, ``/project``,
``/setproject``, ``/queue``, ``/cancel``, and ``/explain``. They complement the project /
concurrency property tests by pinning down concrete replies.

Approach (per the design's Testing Strategy):
- A known ``Config`` is installed via ``set_config`` so ``get_state`` /
  ``get_project_dir`` resolve a whitelisted working directory.
- ``bot._user_states`` is cleared between tests so each test starts from a
  fresh per-chat state (and the default Active_Project).
- A fake authorized ``Update`` exposes ``effective_chat.id`` and an async
  ``effective_message.reply_text`` recorder so replies can be asserted on.
- A fake context carries ``.args`` (the whitespace-split command arguments).
- The async handlers are driven with ``asyncio.run``.
- These handlers never invoke Kiro_CLI, so no executor mock is required.

Covered behaviour / Requirements:
- ``/start`` and ``/help`` list the available commands           (3.1, 3.2)
- ``/explain`` explains bot-only commands without invoking Kiro
- ``/status`` reports chat ID, active project alias/path, task
  state, kiro binary, and timeout - idle and running            (4.1, 4.2, 4.3)
- ``/projects`` lists aliases and paths                          (14.1)
- ``/project`` shows the active alias and path                   (14.2)
- ``/setproject`` without an alias -> usage                      (14.4)
- ``/setproject`` not-in-whitelist -> directed to /projects      (14.5)
- ``/setproject`` missing path rejected, active project unchanged (14.6)
- ``/queue`` running and idle                                    (15.1)
- ``/cancel`` while running cancels and confirms                 (15.2)
- ``/cancel`` while idle replies no active task                  (15.3)
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from bot import (  # noqa: E402
    Config,
    cancel_command,
    explain_command,
    help_command,
    project_command,
    projects_command,
    queue_command,
    set_config,
    setproject_command,
    start_command,
    status_command,
)

ALLOWED_CHAT_ID = 42

# Project aliases used across the tests. ``main`` maps to a path that always
# exists (the current working directory); ``missing`` maps to a path that does
# not exist so the /setproject path-existence rejection (14.6) can be exercised.
MAIN_ALIAS = "main"
SECOND_ALIAS = "second"
MISSING_ALIAS = "missing"

MAIN_PATH = Path.cwd()
SECOND_PATH = Path.cwd().parent
MISSING_PATH = Path.cwd() / "this_path_does_not_exist_xyz"


# ---------------------------------------------------------------------------
# Fakes: a known Config, a minimal Telegram Update/context, and a fake Task.
# ---------------------------------------------------------------------------

def _install_config() -> Config:
    """Install a known configuration whitelisting ``ALLOWED_CHAT_ID``.

    Three projects are configured: ``main`` and ``second`` map to existing
    directories; ``missing`` maps to a path that does not exist so the
    /setproject path-existence check can be exercised. ``main`` is the default
    project, so a fresh ``UserState`` starts there.
    """
    config = Config(
        bot_token="123:abc",
        allowed_chat_ids={ALLOWED_CHAT_ID},
        projects={
            MAIN_ALIAS: MAIN_PATH,
            SECOND_ALIAS: SECOND_PATH,
            MISSING_ALIAS: MISSING_PATH,
        },
        default_project=MAIN_ALIAS,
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


class FakeTask:
    """A stand-in for an in-flight ``asyncio.Task``.

    ``is_task_running`` only calls ``.done()``; ``/cancel`` additionally calls
    ``.cancel()``. This fake records cancellation and reports as not-done so the
    concurrency guard treats it as running.
    """

    def __init__(self, done: bool = False) -> None:
        self._done = done
        self.cancelled = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> None:
        self.cancelled = True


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


@pytest.fixture(autouse=True)
def fresh_state():
    """Install a known Config and clear per-chat state around every test."""
    _install_config()
    bot._user_states.clear()
    yield
    bot._user_states.clear()


# ---------------------------------------------------------------------------
# /start and /help: list the available commands (Requirements 3.1, 3.2).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("handler", [start_command, help_command])
def test_start_and_help_list_commands(handler):
    update, message = _make_update()

    asyncio.run(handler(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    # The listing mentions several command names so the user can discover them.
    for command in ("/run", "/explain", "/status", "/projects", "/setproject", "/cancel"):
        assert command in reply


def test_explain_describes_bot_only_commands():
    update, message = _make_update()

    asyncio.run(explain_command(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    for command in (
        "/runtools",
        "/queue",
        "/logs",
        "/projects",
        "/project",
        "/setproject",
    ):
        assert command in reply
    assert "not Kiro CLI slash commands" in reply


# ---------------------------------------------------------------------------
# /status: report the operational context, idle and running
# (Requirements 4.1, 4.2, 4.3).
# ---------------------------------------------------------------------------

def test_status_reports_idle_with_all_required_fields():
    update, message = _make_update()

    asyncio.run(status_command(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    # All required fields are present (4.1, 4.2, 4.3).
    assert str(ALLOWED_CHAT_ID) in reply         # chat ID
    assert MAIN_ALIAS in reply                    # active project alias
    assert str(MAIN_PATH) in reply                # project path
    assert "idle" in reply                        # task state
    assert "kiro-cli" in reply                    # kiro binary
    assert "300" in reply                         # command timeout


def test_status_reports_running_task_state():
    update, message = _make_update()
    # Force a running task for this chat by seeding its state.
    state = bot.get_state(ALLOWED_CHAT_ID)
    state.current_task = FakeTask(done=False)

    asyncio.run(status_command(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    assert "running" in reply
    assert "idle" not in reply
    # The other required fields are still present.
    assert str(ALLOWED_CHAT_ID) in reply
    assert MAIN_ALIAS in reply
    assert "kiro-cli" in reply
    assert "300" in reply


# ---------------------------------------------------------------------------
# /projects and /project (Requirements 14.1, 14.2).
# ---------------------------------------------------------------------------

def test_projects_lists_aliases_and_paths():
    update, message = _make_update()

    asyncio.run(projects_command(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    for alias, path in (
        (MAIN_ALIAS, MAIN_PATH),
        (SECOND_ALIAS, SECOND_PATH),
        (MISSING_ALIAS, MISSING_PATH),
    ):
        assert alias in reply
        assert str(path) in reply


def test_project_shows_active_alias_and_path():
    update, message = _make_update()

    asyncio.run(project_command(update, _make_context()))

    assert len(message.replies) == 1
    reply = message.replies[0]
    assert MAIN_ALIAS in reply
    assert str(MAIN_PATH) in reply


# ---------------------------------------------------------------------------
# /setproject (Requirements 14.4, 14.5, 14.6).
# ---------------------------------------------------------------------------

def test_setproject_without_alias_replies_usage():
    update, message = _make_update()

    asyncio.run(setproject_command(update, _make_context([])))

    assert len(message.replies) == 1
    assert message.replies[0].startswith("Format: /setproject")
    # Active project is unchanged.
    assert bot.get_state(ALLOWED_CHAT_ID).project_alias == MAIN_ALIAS


def test_setproject_not_in_whitelist_directs_to_projects():
    update, message = _make_update()

    asyncio.run(setproject_command(update, _make_context(["nope"])))

    assert len(message.replies) == 1
    reply = message.replies[0]
    assert "/projects" in reply
    # Active project is unchanged.
    assert bot.get_state(ALLOWED_CHAT_ID).project_alias == MAIN_ALIAS


def test_setproject_missing_path_rejected_and_unchanged():
    update, message = _make_update()
    # Sanity: the configured path for MISSING_ALIAS must not exist for this
    # test to exercise the path-existence rejection (14.6).
    assert not MISSING_PATH.exists()

    asyncio.run(setproject_command(update, _make_context([MISSING_ALIAS])))

    assert len(message.replies) == 1
    reply = message.replies[0]
    # The reply reports the missing path.
    assert str(MISSING_PATH) in reply
    # The active project is unchanged.
    assert bot.get_state(ALLOWED_CHAT_ID).project_alias == MAIN_ALIAS


def test_setproject_valid_alias_changes_active_project():
    """A whitelisted alias with an existing path switches the active project."""
    update, message = _make_update()

    asyncio.run(setproject_command(update, _make_context([SECOND_ALIAS])))

    assert len(message.replies) == 1
    assert SECOND_ALIAS in message.replies[0]
    assert bot.get_state(ALLOWED_CHAT_ID).project_alias == SECOND_ALIAS


# ---------------------------------------------------------------------------
# /queue (Requirement 15.1).
# ---------------------------------------------------------------------------

def test_queue_reports_running():
    update, message = _make_update()
    state = bot.get_state(ALLOWED_CHAT_ID)
    state.current_task = FakeTask(done=False)

    asyncio.run(queue_command(update, _make_context()))

    assert len(message.replies) == 1
    assert "running" in message.replies[0].lower()


def test_queue_reports_idle():
    update, message = _make_update()

    asyncio.run(queue_command(update, _make_context()))

    assert len(message.replies) == 1
    assert "no task" in message.replies[0].lower()


# ---------------------------------------------------------------------------
# /cancel (Requirements 15.2, 15.3).
# ---------------------------------------------------------------------------

def test_cancel_while_running_cancels_and_confirms():
    update, message = _make_update()
    state = bot.get_state(ALLOWED_CHAT_ID)
    task = FakeTask(done=False)
    state.current_task = task

    asyncio.run(cancel_command(update, _make_context()))

    assert task.cancelled is True
    assert len(message.replies) == 1
    assert "cancel" in message.replies[0].lower()


def test_cancel_while_idle_replies_no_active_task():
    update, message = _make_update()

    asyncio.run(cancel_command(update, _make_context()))

    assert len(message.replies) == 1
    assert "no active task" in message.replies[0].lower()
