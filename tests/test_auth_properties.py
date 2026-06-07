"""Property-based test for the authorization decision (Task 2.2).

Uses ``hypothesis`` with ``max_examples=100`` and covers design Correctness
Property 5 for the authorization component in ``bot.py``.

Two facets of the property are exercised:

1. The pure decision function ``is_authorized`` is tested directly across
   generated candidate chat IDs and allowed sets (including the empty set and a
   ``None`` chat ID).
2. The ``require_authorized`` decorator is tested with a fake update/context to
   confirm the wrapped handler body does NOT run on rejection (it is never
   awaited) and DOES run when authorized (it is awaited exactly once).

External effects (Telegram replies, logging) are stubbed with lightweight fake
objects; the async decorator is driven with ``asyncio.run`` so no extra test
dependency is required.
"""

from __future__ import annotations

import asyncio

from hypothesis import given, settings
from hypothesis import strategies as st

import bot
from bot import Config, is_authorized, require_authorized, set_config


# ---------------------------------------------------------------------------
# Fake Telegram objects (no network / no python-telegram-bot dependency)
# ---------------------------------------------------------------------------


class FakeMessage:
    """Minimal stand-in for ``update.effective_message``.

    Records every ``reply_text`` call so the test can assert that an
    unauthorized notice is sent without performing any real I/O.
    """

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


class FakeChat:
    """Minimal stand-in for ``update.effective_chat`` exposing ``id``."""

    def __init__(self, chat_id):
        self.id = chat_id


class FakeUpdate:
    """Minimal stand-in for a Telegram ``Update``.

    Exposes ``effective_chat`` (with ``.id``) and ``effective_message`` (with
    ``.reply_text``) as required by the authorization layer. When ``chat_id`` is
    ``None`` the update carries no ``effective_chat`` so the sender cannot be
    resolved.
    """

    def __init__(self, chat_id):
        self.effective_chat = None if chat_id is None else FakeChat(chat_id)
        self.effective_message = FakeMessage()


def _make_config(allowed: set[int]) -> Config:
    """Build a minimal valid Config carrying the given allowed chat IDs."""
    from pathlib import Path

    return Config(
        bot_token="test-token",
        allowed_chat_ids=set(allowed),
        projects={"main": Path.cwd()},
        default_project="main",
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
    )


# Property 5 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 5: For any candidate chat ID and any set
# of allowed chat IDs, the bot authorizes the request if and only if the
# allowed set is non-empty and the chat ID is a member of it; whenever the
# request is not authorized, no command handler logic runs.
# Validates: Requirements 2.2, 2.3, 2.4, 2.6
@settings(max_examples=100)
@given(
    candidate=st.one_of(st.none(), st.integers()),
    allowed=st.sets(st.integers(), max_size=20),
)
def test_property_5_authorization_decision(candidate, allowed):
    expected = candidate is not None and len(allowed) > 0 and candidate in allowed

    # Facet 1: the pure decision function matches the specified iff.
    assert is_authorized(candidate, allowed) == expected

    # Facet 2: the decorator runs the handler body iff authorized.
    set_config(_make_config(allowed))

    handler_calls = {"count": 0}

    async def handler(update, context):
        handler_calls["count"] += 1

    wrapped = require_authorized(handler)
    update = FakeUpdate(candidate)
    asyncio.run(wrapped(update, context=None))

    if expected:
        # Authorized: the handler body was awaited exactly once.
        assert handler_calls["count"] == 1
    else:
        # Unauthorized: the handler body never ran and the sender received an
        # unauthorized notice instead.
        assert handler_calls["count"] == 0
        assert update.effective_message.replies
        assert "Unauthorized" in update.effective_message.replies[0]


def teardown_module(module):
    """Reset the module-level config installed during the property test."""
    bot._config = None
