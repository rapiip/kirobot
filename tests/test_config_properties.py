"""Property-based tests for the configuration parsing layer (Task 1.2).

These tests use ``hypothesis`` with ``max_examples=100`` and cover design
Correctness Properties 1-4 for the configuration component in ``bot.py``.
External effects are avoided entirely: every function under test is pure.
"""

from __future__ import annotations

import string
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from bot import (
    ConfigError,
    load_config,
    parse_allowed_chat_ids,
    parse_bounded_int,
    parse_projects,
)

# Reusable strategies -------------------------------------------------------

# Aliases are restricted to characters that survive trimming unchanged and do
# not collide with the ',' entry separator or the ':' alias/path separator.
ALIAS_ALPHABET = string.ascii_letters + string.digits + "_-"
alias_strategy = st.text(alphabet=ALIAS_ALPHABET, min_size=1, max_size=10)

# Paths use safe characters with no ',' or ':' so the first-':' split is clean.
# Exclude Windows reserved device names (e.g. CON, PRN, AUX, NUL, COM1-9, LPT1-9,
# including case-insensitive and extension forms like NUL.txt) and incomplete UNC
# prefixes ('//...') because on Windows Python 3.12 Path('//./NUL').is_absolute()
# and Path('//a').is_absolute() return False.
WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _is_valid_test_path(path: str) -> bool:
    if path.startswith("//"):
        return False
    for segment in path.replace("\\", "/").split("/"):
        if not segment:
            continue
        stem = segment.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_DEVICE_NAMES:
            return False
    return True


PATH_ALPHABET = string.ascii_letters + string.digits + "_-./"
path_strategy = st.text(alphabet=PATH_ALPHABET, min_size=1, max_size=20).filter(
    _is_valid_test_path
)

WHITESPACE = [" ", "\t", "  ", " \t ", ""]


def _parses_as_int(text: str) -> bool:
    try:
        int(text)
        return True
    except ValueError:
        return False


# Property 1 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 1: For any set of integer chat IDs
# rendered as a comma-separated string with arbitrary surrounding whitespace
# and arbitrary empty entries interspersed, parse_allowed_chat_ids returns
# exactly that set of integers.
# Validates: Requirements 1.3
@settings(max_examples=100)
@given(st.sets(st.integers(), min_size=1, max_size=20), st.data())
def test_property_1_allowed_chat_ids_recovers_set(ids, data):
    entries = []
    for chat_id in ids:
        left = data.draw(st.sampled_from(WHITESPACE))
        right = data.draw(st.sampled_from(WHITESPACE))
        entries.append(f"{left}{chat_id}{right}")

    # Intersperse arbitrary empty / whitespace-only entries.
    num_empty = data.draw(st.integers(min_value=0, max_value=5))
    for _ in range(num_empty):
        entries.append(data.draw(st.sampled_from(WHITESPACE)))

    entries = data.draw(st.permutations(entries))
    raw = ",".join(entries)

    assert parse_allowed_chat_ids(raw) == ids


# Property 2 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 2: For any integer value,
# parse_bounded_int returns that value unchanged when it lies within the
# field's valid range, and raises ConfigError when it is non-numeric or falls
# outside the range; when the raw value is absent it returns the field default.
# Validates: Requirements 1.10, 1.12
@settings(max_examples=100)
@given(st.data())
def test_property_2_bounded_int_range_and_defaults(data):
    low = data.draw(st.integers(min_value=-1000, max_value=1000))
    high = data.draw(st.integers(min_value=low, max_value=low + 2000))
    default = data.draw(st.integers(min_value=low, max_value=high))

    # In-range value is returned unchanged.
    value = data.draw(st.integers(min_value=low, max_value=high))
    assert (
        parse_bounded_int(str(value), name="X", default=default, low=low, high=high)
        == value
    )

    # Absent value returns the default.
    assert (
        parse_bounded_int(None, name="X", default=default, low=low, high=high)
        == default
    )

    # Out-of-range integer raises ConfigError. Construct one directly (either
    # strictly below low or strictly above high) so generation is efficient.
    out_of_range = data.draw(
        st.one_of(
            st.integers(max_value=low - 1),
            st.integers(min_value=high + 1),
        )
    )
    with pytest.raises(ConfigError):
        parse_bounded_int(
            str(out_of_range), name="X", default=default, low=low, high=high
        )

    # Non-numeric, non-empty value raises ConfigError. Build it from a
    # non-empty letter prefix plus arbitrary trailing text so it never parses
    # as an integer and never trims to empty.
    non_numeric = data.draw(
        st.tuples(
            st.text(alphabet=string.ascii_letters, min_size=1, max_size=5),
            st.text(max_size=8),
        ).map(lambda parts: parts[0] + parts[1])
    )
    assert not _parses_as_int(non_numeric.strip())
    with pytest.raises(ConfigError):
        parse_bounded_int(
            non_numeric, name="X", default=default, low=low, high=high
        )


# Property 3 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 3: For any collection of valid
# alias:path pairs rendered as a comma-separated string, parse_projects returns
# a mapping whose keys are exactly the provided aliases and whose every value is
# an absolute, resolved path.
# Validates: Requirements 1.6
@settings(max_examples=100)
@given(st.dictionaries(alias_strategy, path_strategy, min_size=1, max_size=10))
def test_property_3_projects_resolved_absolute_paths(mapping):
    raw = ",".join(f"{alias}:{path}" for alias, path in mapping.items())
    cwd = Path.cwd()

    result = parse_projects(raw, cwd)

    assert set(result.keys()) == set(mapping.keys())
    for alias, path in mapping.items():
        resolved = result[alias]
        assert _is_valid_test_path(path)
        assert resolved.is_absolute()
        assert resolved == Path(path).expanduser().resolve()


# Property 4 ----------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 4: For any non-empty projects mapping and
# any DEFAULT_PROJECT value, the resolved default project is always a key
# present in the mapping; and when the provided value is itself a valid alias,
# the resolved default equals it.
# Validates: Requirements 1.9
@settings(max_examples=100)
@given(
    st.dictionaries(alias_strategy, path_strategy, min_size=1, max_size=10),
    st.data(),
)
def test_property_4_default_project_always_valid_alias(mapping, data):
    aliases = sorted(mapping.keys())
    default_value = data.draw(
        st.one_of(st.sampled_from(aliases), st.text(max_size=12))
    )

    env = {
        "BOT_TOKEN": "test-token",
        "ALLOWED_CHAT_IDS": "123",
        "PROJECTS": ",".join(f"{a}:{p}" for a, p in mapping.items()),
        "DEFAULT_PROJECT": default_value,
    }

    config = load_config(env, Path.cwd())

    # The resolved default is always a real alias in the mapping.
    assert config.default_project in config.projects
    # When the provided value is itself a valid alias, it is used verbatim.
    if default_value in config.projects:
        assert config.default_project == default_value
