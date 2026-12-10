"""Unit tests for M6.1 security, rate limiting, rotating logs, and deployment templates."""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from bot import (  # noqa: E402
    Config,
    ExecResult,
    build_application,
    check_rate_limit,
    confirm_callback_handler,
    create_pending_confirmation,
    delete_session_command,
    load_config,
    record_rate_limit,
    run_command,
    runtrusted_command,
    set_config,
    setup_logging,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CHAT_ID = 1001
OTHER_CHAT_ID = 2002


def _install_confirmed_config(*, rate_limit_seconds: int = 0, confirm_ttl_seconds: int = 60) -> Config:
    config = Config(
        bot_token="123:abc",
        allowed_chat_ids={CHAT_ID, OTHER_CHAT_ID},
        projects={"main": Path.cwd()},
        default_project="main",
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
        rate_limit_seconds=rate_limit_seconds,
        confirm_high_risk=True,
        confirm_ttl_seconds=confirm_ttl_seconds,
    )
    set_config(config)
    return config


@pytest.fixture(autouse=True)
def _cleanup_state():
    bot._user_states.clear()
    bot._pending_confirmations.clear()
    yield
    bot._user_states.clear()
    bot._pending_confirmations.clear()


def _make_command_update(chat_id: int = CHAT_ID):
    replies: list[tuple[str, object]] = []

    async def reply_text(text: str, reply_markup=None):
        replies.append((text, reply_markup))

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=SimpleNamespace(reply_text=reply_text),
    )
    return update, replies


def _make_callback_update(chat_id: int, data: str):
    answers: list[tuple[tuple, dict]] = []
    edits: list[str] = []
    replies: list[str] = []

    async def answer(*args, **kwargs):
        answers.append((args, kwargs))

    async def edit_message_text(text: str):
        edits.append(text)

    async def reply_text(text: str):
        replies.append(text)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        reply_text=reply_text,
    )
    query = SimpleNamespace(
        data=data,
        message=message,
        answer=answer,
        edit_message_text=edit_message_text,
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message,
        callback_query=query,
    )
    return update, answers, edits, replies


def test_load_config_enables_confirmation_and_rate_limit_by_default():
    cfg = load_config(
        {"BOT_TOKEN": "123:abc", "ALLOWED_CHAT_IDS": "42"},
        Path.cwd(),
    )
    assert cfg.confirm_high_risk is True
    assert cfg.rate_limit_seconds == bot.DEFAULT_RATE_LIMIT_SECONDS
    assert cfg.confirm_ttl_seconds == bot.DEFAULT_CONFIRM_TTL_SECONDS


def test_runtrusted_prompts_inline_confirmation_and_executes_on_confirm(monkeypatch):
    _install_confirmed_config()
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="trusted ok"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    update, replies = _make_command_update(CHAT_ID)
    asyncio.run(runtrusted_command(update, SimpleNamespace(args=["deploy", "now"])))

    mock_run.assert_not_awaited()
    assert len(replies) == 1
    text, markup = replies[0]
    assert "Confirm /runtrusted" in text
    assert markup is not None
    buttons = markup.inline_keyboard[0]
    confirm_data = buttons[0].callback_data
    assert confirm_data.startswith("confirm:")

    cb_update, answers, edits, cb_replies = _make_callback_update(CHAT_ID, confirm_data)
    asyncio.run(confirm_callback_handler(cb_update, SimpleNamespace()))

    mock_run.assert_awaited_once()
    assert mock_run.await_args.args[0] == [
        "chat",
        "--no-interactive",
        "--trust-all-tools",
        "--wrap",
        "never",
        "deploy now",
    ]
    assert answers and answers[0][0] == ("Confirmed.",)
    assert any("Confirmed /runtrusted" in e for e in edits)
    assert any("trusted ok" in r for r in cb_replies)


def test_delete_session_prompts_inline_confirmation_and_cancels(monkeypatch):
    _install_confirmed_config()
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="deleted"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    update, replies = _make_command_update(CHAT_ID)
    asyncio.run(delete_session_command(update, SimpleNamespace(args=["sess-99"])))

    mock_run.assert_not_awaited()
    assert len(replies) == 1
    _, markup = replies[0]
    cancel_data = markup.inline_keyboard[0][1].callback_data
    assert cancel_data.startswith("cancel:")

    cb_update, answers, edits, _ = _make_callback_update(CHAT_ID, cancel_data)
    asyncio.run(confirm_callback_handler(cb_update, SimpleNamespace()))

    mock_run.assert_not_awaited()
    assert answers[0][0] == ("Cancelled.",)
    assert any("Cancelled /delete_session" in e for e in edits)


def test_callback_rejects_mismatched_chat_id(monkeypatch):
    _install_confirmed_config()
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="deleted"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    pending = create_pending_confirmation(CHAT_ID, "delete_session", ("sess-1",))
    cb_update, answers, _, _ = _make_callback_update(
        OTHER_CHAT_ID, f"confirm:{pending.token}"
    )
    asyncio.run(confirm_callback_handler(cb_update, SimpleNamespace()))

    mock_run.assert_not_awaited()
    assert answers[0][1].get("show_alert") is True
    assert pending.token in bot._pending_confirmations


def test_callback_rejects_unauthorized_chat_id(monkeypatch):
    _install_confirmed_config()
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="deleted"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    pending = create_pending_confirmation(CHAT_ID, "delete_session", ("sess-1",))
    cb_update, answers, _, _ = _make_callback_update(
        999999, f"confirm:{pending.token}"
    )
    asyncio.run(confirm_callback_handler(cb_update, SimpleNamespace()))

    mock_run.assert_not_awaited()
    assert answers[0][0] == ("Unauthorized.",)
    assert answers[0][1].get("show_alert") is True


def test_callback_rejects_expired_token(monkeypatch):
    _install_confirmed_config()
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="ok"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    pending = create_pending_confirmation(
        CHAT_ID, "runtrusted", ("hello",), ttl_seconds=10, now=100.0
    )
    monkeypatch.setattr(bot.time, "monotonic", lambda: 150.0)

    cb_update, answers, edits, _ = _make_callback_update(
        CHAT_ID, f"confirm:{pending.token}"
    )
    asyncio.run(confirm_callback_handler(cb_update, SimpleNamespace()))

    mock_run.assert_not_awaited()
    assert "expired" in answers[0][0][0].lower()
    assert any("expired" in e.lower() for e in edits)


def test_rate_limiter_pure_helpers_and_handler_enforcement(monkeypatch):
    _install_confirmed_config(rate_limit_seconds=5)
    mock_run = AsyncMock(return_value=ExecResult(exit_code=0, output="ok"))
    monkeypatch.setattr(bot, "run_kiro", mock_run)

    state = bot.get_state(CHAT_ID)
    assert check_rate_limit(state, 5.0, now=10.0) == 0.0
    record_rate_limit(state, now=10.0)
    assert check_rate_limit(state, 5.0, now=12.0) == pytest.approx(3.0)
    assert check_rate_limit(state, 5.0, now=16.0) == 0.0

    bot._user_states.clear()
    clock = {"t": 100.0}
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock["t"])

    update1, replies1 = _make_command_update(CHAT_ID)
    asyncio.run(run_command(update1, SimpleNamespace(args=["first"])))
    assert mock_run.await_count == 1
    assert any("ok" in t for t, _ in replies1)

    clock["t"] = 101.0
    update2, replies2 = _make_command_update(CHAT_ID)
    asyncio.run(run_command(update2, SimpleNamespace(args=["second"])))
    assert mock_run.await_count == 1
    assert "Rate limit active" in replies2[0][0]


def test_setup_logging_attaches_rotating_file_handler(tmp_path):
    target_dir = tmp_path / "logs"
    # Remove any pre-existing test handlers targeting this temp dir
    log_path = setup_logging(target_dir, max_bytes=2048, backup_count=3)
    try:
        assert log_path == target_dir / bot.LOG_FILE_NAME
        matching = [
            h
            for h in bot.logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
            and os.path.abspath(h.baseFilename) == os.path.abspath(str(log_path))
        ]
        assert len(matching) == 1
        assert matching[0].maxBytes == 2048
        assert matching[0].backupCount == 3
    finally:
        for h in list(bot.logger.handlers):
            if os.path.abspath(getattr(h, "baseFilename", "")) == os.path.abspath(str(log_path)):
                bot.logger.removeHandler(h)
                h.close()


def test_build_application_registers_callback_handler():
    cfg = _install_confirmed_config()
    app = build_application(cfg)
    from telegram.ext import CallbackQueryHandler

    handlers = app.handlers.get(0, [])
    assert any(isinstance(h, CallbackQueryHandler) for h in handlers)


def test_deployment_templates_exist_and_avoid_hardcoded_secrets():
    dockerfile = REPO_ROOT / "Dockerfile"
    service = REPO_ROOT / "deploy" / "kiro-tele.service"
    assert dockerfile.is_file()
    assert service.is_file()

    df_text = dockerfile.read_text(encoding="utf-8")
    assert "python:3.12" in df_text
    assert "bot.py" in df_text

    svc_text = service.read_text(encoding="utf-8")
    assert "EnvironmentFile=" in svc_text
    assert "ExecStart=" in svc_text
    assert "BOT_TOKEN=" not in svc_text
