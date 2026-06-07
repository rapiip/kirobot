"""Property-based tests for the output formatter (Task 5.2).

These tests use ``hypothesis`` with ``max_examples=100`` and cover design
Correctness Properties 9 and 10 for the output-formatter component in
``bot.py``:

* Property 9 exercises the *send path* (:func:`bot.send_output`) end to end with
  a fake Telegram update that records every reply. It asserts the exit code is
  surfaced and that concatenating the chunk bodies reproduces the full output.
* Property 10 exercises :func:`bot.chunk_output` directly: chunking is lossless
  and bounded, and a single chunk is produced when the text fits. The empty/
  blank case (which returns the placeholder) is handled separately so the
  losslessness assertion only applies to non-empty text.

The pure ``chunk_output`` needs no mocking; the ``send_output`` test uses a
fake update whose ``effective_message.reply_text`` is async and records the
sent messages, and drives the coroutine via ``asyncio.run``.
"""

from __future__ import annotations

import asyncio

from hypothesis import given, settings
from hypothesis import strategies as st

from bot import (
    NO_OUTPUT_PLACEHOLDER,
    ExecResult,
    chunk_output,
    send_output,
)


# Fake Telegram plumbing ----------------------------------------------------


class _FakeMessage:
    """Records the text passed to each ``reply_text`` call.

    ``reply_text`` is async to match the real ``telegram`` API so the send
    path can be driven exactly as it runs in production.
    """

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


class _FakeUpdate:
    """Minimal stand-in for ``telegram.Update`` exposing ``effective_message``."""

    def __init__(self, message: _FakeMessage) -> None:
        self.effective_message = message


def _send(result: ExecResult, chunk_size: int) -> list[str]:
    """Drive :func:`send_output` with a fake update and return recorded replies."""
    message = _FakeMessage()
    update = _FakeUpdate(message)
    asyncio.run(send_output(update, result, chunk_size))
    return message.replies


# Reusable strategies -------------------------------------------------------

# Output text covering empty, whitespace, unicode, and long content. Newlines
# and multibyte characters must round-trip through chunking unchanged.
output_text = st.text(max_size=400)
nonblank_output_text = st.text(min_size=1, max_size=400).filter(
    lambda s: s.strip() != ""
)
# Exit codes: zero, typical non-zero, and the executor's -1 sentinel.
exit_code = st.one_of(
    st.just(0),
    st.integers(min_value=-1, max_value=255),
)
chunk_size = st.integers(min_value=1, max_value=64)


# Property 9 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 9: For any exit code and any captured
# output text, the formatted reply includes the exit code and the full output
# text; a zero exit code and a non-zero exit code both surface the code
# together with the output.
# Validates: Requirements 6.4, 6.5, 8.4, 8.5, 17.4, 17.5
@settings(max_examples=100)
@given(code=exit_code, text=nonblank_output_text, size=chunk_size)
def test_property_9_send_surfaces_exit_code_and_full_output(code, text, size):
    result = ExecResult(exit_code=code, output=text)
    replies = _send(result, size)

    # At least one reply is always sent.
    assert replies, "send_output must produce at least one reply"

    # Every reply carries the exit code in its header, regardless of sign.
    for reply in replies:
        assert f"[exit {code}]" in reply

    # Each reply is "<header>\n<chunk-body>"; recover the body after the first
    # newline so the header text never contaminates the reconstructed output.
    bodies = [reply.split("\n", 1)[1] for reply in replies]

    # Concatenating the chunk bodies in order reproduces the full output text.
    assert "".join(bodies) == text


# Feature: kiro-telegram-bot, Property 9: both zero and non-zero exit codes
# surface the code together with the output (explicit zero/non-zero coverage).
# Validates: Requirements 6.4, 6.5, 8.4, 8.5, 17.4, 17.5
@settings(max_examples=100)
@given(text=nonblank_output_text, size=chunk_size)
def test_property_9_zero_and_nonzero_codes_both_surface(text, size):
    for code in (0, 1):
        replies = _send(ExecResult(exit_code=code, output=text), size)
        assert replies
        assert all(f"[exit {code}]" in reply for reply in replies)
        bodies = [reply.split("\n", 1)[1] for reply in replies]
        assert "".join(bodies) == text


# Feature: kiro-telegram-bot, Property 9: empty/blank captured output still
# surfaces the exit code together with the placeholder, so the user always
# receives a reply carrying the code.
# Validates: Requirements 6.4, 6.5, 8.4, 8.5, 17.4, 17.5
@settings(max_examples=100)
@given(
    code=exit_code,
    text=st.text(alphabet=" \t\n\r\f\v", max_size=12),
    size=chunk_size,
)
def test_property_9_empty_output_sends_placeholder_with_exit_code(code, text, size):
    replies = _send(ExecResult(exit_code=code, output=text), size)

    # Exactly one reply is produced for the placeholder, and it carries both
    # the exit code header and the placeholder body.
    assert len(replies) == 1
    assert f"[exit {code}]" in replies[0]
    assert NO_OUTPUT_PLACEHOLDER in replies[0]


# Property 10 ---------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 10: For any output text and any
# OUTPUT_CHUNK_SIZE of at least 1, chunk_output produces an ordered list of
# chunks each no longer than OUTPUT_CHUNK_SIZE whose concatenation in order
# equals the original text; when the text fits within the size it yields a
# single chunk.
# Validates: Requirements 17.1, 17.2
@settings(max_examples=100)
@given(text=nonblank_output_text, size=chunk_size)
def test_property_10_chunking_is_lossless_and_bounded(text, size):
    chunks = chunk_output(text, size)

    # Bounded: every chunk is at most ``size`` long.
    assert all(len(chunk) <= size for chunk in chunks)

    # Lossless: concatenation in order reproduces the original text exactly.
    assert "".join(chunks) == text

    # When the text fits within the size, a single chunk is produced.
    if len(text) <= size:
        assert len(chunks) == 1


# Feature: kiro-telegram-bot, Property 10: empty/blank text yields a single
# placeholder chunk (handled separately from the losslessness contract).
# Validates: Requirements 17.1, 17.2
@settings(max_examples=100)
@given(
    text=st.text(alphabet=" \t\n\r\f\v", max_size=12),
    size=chunk_size,
)
def test_property_10_blank_text_yields_placeholder(text, size):
    # Blank (empty or whitespace-only) input is not subject to losslessness;
    # it produces exactly one placeholder chunk so the caller always replies.
    chunks = chunk_output(text, size)
    assert chunks == [NO_OUTPUT_PLACEHOLDER]
