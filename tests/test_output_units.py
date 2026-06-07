"""Unit tests for the empty-output placeholder (Task 5.3).

These example/edge-case tests complement the property-based tests in
``test_output_properties.py``. They focus specifically on the empty-output
placeholder behavior required by the design's Output formatter
(Requirement 17.3): a Kiro_CLI invocation that produces no output must still
result in a reply containing the ``NO_OUTPUT_PLACEHOLDER`` message.

Covered behaviors:
- ``chunk_output("", n)`` returns a single placeholder chunk.
- ``chunk_output("   ", n)`` (whitespace only) returns a single placeholder chunk.
- ``send_output`` with an ``ExecResult`` whose output is empty sends a reply
  containing the placeholder.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import (  # noqa: E402
    NO_OUTPUT_PLACEHOLDER,
    ExecResult,
    chunk_output,
    normalize_output,
    sanitize_output,
    send_output,
)


# ---------------------------------------------------------------------------
# Fakes: a minimal stand-in for a Telegram Update that records replies.
# ---------------------------------------------------------------------------

class FakeMessage:
    """Records the texts passed to ``reply_text`` (an async coroutine)."""

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


class FakeUpdate:
    """Minimal Update stand-in exposing ``effective_message``."""

    def __init__(self, message: FakeMessage) -> None:
        self.effective_message = message


# ---------------------------------------------------------------------------
# chunk_output placeholder behavior (Requirement 17.3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("chunk_size", [1, 10, 3500])
def test_chunk_output_empty_string_returns_placeholder(chunk_size: int) -> None:
    """Empty output yields a single placeholder chunk regardless of size."""
    assert chunk_output("", chunk_size) == [NO_OUTPUT_PLACEHOLDER]


@pytest.mark.parametrize("chunk_size", [1, 10, 3500])
@pytest.mark.parametrize("blank", ["   ", "\t", "\n", " \n\t "])
def test_chunk_output_whitespace_only_returns_placeholder(
    blank: str, chunk_size: int
) -> None:
    """Whitespace-only output is treated as empty -> placeholder chunk."""
    assert chunk_output(blank, chunk_size) == [NO_OUTPUT_PLACEHOLDER]


# ---------------------------------------------------------------------------
# send_output placeholder behavior (Requirement 17.3)
# ---------------------------------------------------------------------------

def test_send_output_empty_output_replies_with_placeholder() -> None:
    """An ExecResult with empty output sends a reply containing the placeholder."""
    message = FakeMessage()
    update = FakeUpdate(message)
    result = ExecResult(exit_code=0, output="")

    asyncio.run(send_output(update, result, chunk_size=3500))

    assert len(message.replies) == 1
    assert NO_OUTPUT_PLACEHOLDER in message.replies[0]


def test_send_output_whitespace_output_replies_with_placeholder() -> None:
    """Whitespace-only output also surfaces the placeholder in the reply."""
    message = FakeMessage()
    update = FakeUpdate(message)
    result = ExecResult(exit_code=2, output="   \n\t ")

    asyncio.run(send_output(update, result, chunk_size=3500))

    assert len(message.replies) == 1
    # The exit code is surfaced alongside the placeholder content.
    assert NO_OUTPUT_PLACEHOLDER in message.replies[0]
    assert "2" in message.replies[0]


def test_sanitize_output_removes_ansi_and_terminal_noise() -> None:
    dirty = (
        "\x1b[m> \x1b[0mHalo\x1b[0m\n"
        "<｜DSML｜function_calls\n"
        "Introspecting to get you the right information [mode: semantic]\n"
        "- Completed in 1.797s\n"
        "\x1b[?25l\n"
        "▸ Credits: 0.21 • Time: 25s\n"
    )

    cleaned = sanitize_output(dirty)

    assert cleaned == "> Halo"


def test_normalize_output_sanitizes_stdout_and_stderr() -> None:
    output = normalize_output("\x1b[1mOK\x1b[0m", "\x1b[31mWARN\x1b[0m")

    assert output == "OK\n\n[stderr]\nWARN"
