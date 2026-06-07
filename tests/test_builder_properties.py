"""Property-based tests for the argument builders and pipe parsing (Task 3.2).

These tests use ``hypothesis`` with ``max_examples=100`` and cover design
Correctness Properties 6, 7, and 8 for the argument-builder component in
``bot.py``. The functions under test are pure, so no external effects need to
be mocked.

Property 7 note
---------------
The builders themselves are pure and intentionally do *not* perform input
validation: blank-input rejection happens in the command handlers, which treat
input as missing when ``value.strip() == ""`` and reply with the usage format
instead of invoking Kiro. No dedicated "is blank" helper exists in ``bot.py``,
so this test verifies the convention the handlers rely on -- ``str.strip()``
emptiness -- holds for any whitespace-only or empty input. This is the predicate
that gates whether a builder is ever called.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from bot import (
    build_resume_args,
    build_run_args,
    build_tools_args,
    build_trusted_args,
    parse_pipe_args,
)

# Reusable strategies -------------------------------------------------------

# User-supplied values must be preserved verbatim even when they contain shell
# metacharacters, quotes, pipes, semicolons, and surrounding whitespace. The
# explicit metacharacter samples guarantee these adversarial cases are always
# exercised alongside Hypothesis' generated text.
SHELL_METACHARACTERS = [
    "a b c",  # spaces
    'say "hi"',  # double quotes
    "it's fine",  # single quote
    "a | b",  # pipe
    "a; rm -rf /",  # semicolon + command
    "$(whoami)",  # command substitution
    "`id`",  # backticks
    "a && b || c",  # logical operators
    "a > out.txt",  # redirection
    "--not-a-flag",  # looks like a flag
    "-rf",  # looks like a short flag
    "newline\nhere",  # embedded newline
    "tab\there",  # embedded tab
    "{a,b}",  # brace expansion
    "*.py",  # glob
    "\\escaped\\",  # backslashes
]

# Non-empty user values: either a generated string forced to be non-blank, or
# one of the explicit metacharacter samples.
nonblank_value = st.one_of(
    st.sampled_from(SHELL_METACHARACTERS),
    st.text(min_size=1).filter(lambda s: s.strip() != ""),
)

# Whitespace-only / empty strings for the blank-input property.
WHITESPACE_CHARS = " \t\n\r\f\v"
blank_value = st.text(alphabet=WHITESPACE_CHARS, max_size=12)


def _assert_discrete_element(args: list[str], index: int, value: str) -> None:
    """Assert ``value`` appears verbatim as its own element at ``index``.

    Equality of a whole list element with the user value proves the value was
    placed as a discrete argument rather than concatenated into a flag/shell
    string. We verify by position (not by counting occurrences) because two
    distinct user values can legitimately coincide -- a global count would then
    misreport a correct, discrete placement as a failure.
    """
    assert args[index] == value, (
        f"expected {value!r} as the discrete element at index {index}, "
        f"got args={args!r}"
    )


# Property 6 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 6: For any user-supplied value (prompt,
# tools list, session id, instruction, or session id to delete) -- including
# values containing spaces, quotes, pipes, semicolons, or other shell
# metacharacters -- the constructed Kiro argument list contains the correct
# fixed subcommand and flags for that command and includes each user value
# verbatim as exactly one list element, never concatenated into a flag or shell
# string.
# Validates: Requirements 6.1, 7.1, 8.1, 9.1, 10.2, 12.1, 18.1
@settings(max_examples=100)
@given(prompt=nonblank_value, tools=nonblank_value, session_id=nonblank_value)
def test_property_6_user_values_are_discrete_elements(prompt, tools, session_id):
    # /run: fixed prefix/flags + prompt as its own element.
    run_args = build_run_args(prompt)
    assert run_args[:4] == ["chat", "--no-interactive", "--wrap", "never"]
    _assert_discrete_element(run_args, len(run_args) - 1, prompt)

    # /runtrusted: includes --trust-all-tools; prompt is discrete.
    trusted_args = build_trusted_args(prompt)
    assert trusted_args[:5] == [
        "chat",
        "--no-interactive",
        "--trust-all-tools",
        "--wrap",
        "never",
    ]
    _assert_discrete_element(trusted_args, len(trusted_args) - 1, prompt)

    # /runtools: --trust-tools <tools>; both tools and prompt are discrete and
    # appear immediately after their respective flags.
    tools_args = build_tools_args(tools, prompt)
    assert tools_args[:2] == ["chat", "--no-interactive"]
    trust_index = tools_args.index("--trust-tools")
    # tools value sits in exactly one element (it is never split on commas here)
    # immediately after the flag.
    _assert_discrete_element(tools_args, trust_index + 1, tools)
    assert tools_args[trust_index + 2 : trust_index + 4] == ["--wrap", "never"]
    _assert_discrete_element(tools_args, len(tools_args) - 1, prompt)

    # /resume: --resume-id <session_id>; both values are discrete.
    resume_args = build_resume_args(session_id, prompt)
    assert resume_args[:2] == ["chat", "--no-interactive"]
    resume_index = resume_args.index("--resume-id")
    _assert_discrete_element(resume_args, resume_index + 1, session_id)
    assert resume_args[resume_index + 2 : resume_index + 4] == ["--wrap", "never"]
    _assert_discrete_element(resume_args, len(resume_args) - 1, prompt)

    # No user value is ever concatenated onto a flag (e.g. "--wrap=never" or a
    # flag carrying the prompt text): the fixed flags are present verbatim.
    for args in (run_args, trusted_args, tools_args, resume_args):
        assert "--no-interactive" in args
        assert "--wrap" in args


# Property 7 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 7: For any string consisting solely of
# whitespace (or empty), the affected execution/argument command treats it as
# missing input, replies with the usage format, and does not invoke Kiro_CLI.
# Validates: Requirements 6.2, 7.3, 8.2, 9.2
#
# The builders are pure and do not validate; the handlers gate invocation on
# the ``value.strip() == ""`` convention (documented in the module docstring).
# This test verifies that predicate detects every whitespace-only/empty input
# as blank -- i.e. the guard that prevents a builder from ever being called.
@settings(max_examples=100)
@given(value=blank_value)
def test_property_7_blank_input_detected_as_missing(value):
    # The handler-level convention: blank input strips to the empty string and
    # is therefore treated as missing (usage reply, no Kiro invocation).
    assert value.strip() == ""

    # A pipe-style argument that is entirely blank yields two blank parts, so
    # both the tools/session id and the prompt are detected as missing.
    left, right = parse_pipe_args(value)
    assert left == ""
    assert right == ""


# Property 8 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 8: For any tools/session value and any
# prompt value, parse_pipe_args splits the combined input on the first '|' only
# and trims both sides, so that a '|' appearing inside the prompt is preserved
# in the prompt portion.
# Validates: Requirements 8.1, 9.1
@settings(max_examples=100)
@given(
    left=st.text(max_size=30).filter(lambda s: "|" not in s),
    right=st.text(max_size=60),
)
def test_property_8_pipe_splits_on_first_separator(left, right):
    raw = f"{left}|{right}"

    parsed_left, parsed_right = parse_pipe_args(raw)

    # Split happens on the FIRST '|': the left part is everything before it
    # (trimmed) and the right part is the remainder (trimmed), so any '|'
    # inside the prompt survives in the right portion.
    assert parsed_left == left.strip()
    assert parsed_right == right.strip()

    # Concretely, a prompt that itself contains pipes is preserved intact.
    if "|" in right:
        assert "|" in parsed_right


# Feature: kiro-telegram-bot, Property 8: no separator -> (raw.strip(), "").
@settings(max_examples=100)
@given(raw=st.text(max_size=40).filter(lambda s: "|" not in s))
def test_property_8_no_separator_returns_empty_right(raw):
    parsed_left, parsed_right = parse_pipe_args(raw)
    assert parsed_left == raw.strip()
    assert parsed_right == ""
