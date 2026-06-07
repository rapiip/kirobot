"""Property-based test for the log tail helper (Task 10.2).

This test uses ``hypothesis`` with ``max_examples=100`` and covers design
Correctness Property 15 for the logging component in ``bot.py``.

Property 15 exercises the pure :func:`bot.tail_lines` helper directly (no
filesystem access required): for any sequence of log lines and any positive
``LOG_LINES`` value ``n``, the tail returns at most ``n`` lines and those lines
are exactly the final lines of the sequence in their original order.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from bot import tail_lines


# A "line" is a string without embedded newlines, matching the notion of a
# discrete log line in the sequence.
_line = st.text(
    alphabet=st.characters(blacklist_characters="\r\n"),
    max_size=40,
)


# Feature: kiro-telegram-bot, Property 15: For any sequence of log lines and
# any positive LOG_LINES value, the /logs tail returns at most LOG_LINES lines,
# and those lines are exactly the final lines of the sequence in their original
# order.
# Validates: Requirements 19.3
@settings(max_examples=100)
@given(
    lines=st.lists(_line, max_size=50),
    n=st.integers(min_value=1, max_value=100),
)
def test_tail_lines_returns_last_n_in_order(lines: list[str], n: int) -> None:
    result = tail_lines(lines, n)

    # At most n lines, and exactly min(n, len(lines)) when fewer are available.
    assert len(result) == min(n, len(lines))
    # The returned lines are exactly the final lines, in original order.
    assert result == lines[-n:]
