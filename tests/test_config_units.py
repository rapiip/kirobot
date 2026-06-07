"""Unit tests for startup configuration failures and defaults (Task 1.3).

These example/edge-case tests complement the property-based tests in
``test_config_properties.py``. They cover the specific startup failure modes
and default-application behaviors called out in the design's Testing Strategy:

- Empty/missing ``BOT_TOKEN`` raises ``ConfigError`` (Requirement 1.2).
- Zero valid chat IDs raises ``ConfigError`` (Requirement 1.5).
- Malformed ``PROJECTS`` entries raise ``ConfigError`` (Requirement 1.7).
- No ``PROJECTS`` provided -> single project ``main`` mapped to cwd (1.8).
- Absent bounded ints fall back to defaults 300/3500/80 (Requirement 1.11).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make the project root importable so ``import bot`` works regardless of the
# directory pytest is invoked from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import (  # noqa: E402
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_LOG_LINES,
    DEFAULT_OUTPUT_CHUNK_SIZE,
    ConfigError,
    load_config,
    parse_allowed_chat_ids,
    parse_projects,
)


def _base_env(**overrides: str) -> dict[str, str]:
    """A minimal valid environment, with optional per-test overrides."""
    env = {
        "BOT_TOKEN": "123:abc",
        "ALLOWED_CHAT_IDS": "42",
        "PROJECTS": "main:/srv/project",
    }
    env.update(overrides)
    return env


# ---------------------------------------------------------------------------
# Requirement 1.2: Empty/missing BOT_TOKEN raises ConfigError.
# ---------------------------------------------------------------------------

def test_missing_bot_token_raises_config_error():
    env = _base_env()
    del env["BOT_TOKEN"]
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        load_config(env, Path.cwd())


def test_empty_bot_token_raises_config_error():
    env = _base_env(BOT_TOKEN="")
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        load_config(env, Path.cwd())


def test_whitespace_only_bot_token_raises_config_error():
    env = _base_env(BOT_TOKEN="   ")
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        load_config(env, Path.cwd())


# ---------------------------------------------------------------------------
# Requirement 1.5: Zero valid chat IDs raises ConfigError.
# ---------------------------------------------------------------------------

def test_empty_allowed_chat_ids_raises_config_error():
    env = _base_env(ALLOWED_CHAT_IDS="")
    with pytest.raises(ConfigError, match="zero valid chat IDs"):
        load_config(env, Path.cwd())


def test_whitespace_and_commas_only_chat_ids_raises_config_error():
    # Only separators/whitespace -> no valid IDs remain after parsing.
    env = _base_env(ALLOWED_CHAT_IDS="  , ,  ")
    with pytest.raises(ConfigError, match="zero valid chat IDs"):
        load_config(env, Path.cwd())


def test_parse_allowed_chat_ids_zero_ids_direct():
    with pytest.raises(ConfigError, match="zero valid chat IDs"):
        parse_allowed_chat_ids("")


# ---------------------------------------------------------------------------
# Requirement 1.7: Malformed PROJECTS entries raise ConfigError.
# ---------------------------------------------------------------------------

def test_projects_entry_missing_separator_raises_config_error():
    env = _base_env(PROJECTS="noseparator")
    with pytest.raises(ConfigError, match="separator"):
        load_config(env, Path.cwd())


def test_projects_entry_empty_alias_raises_config_error():
    env = _base_env(PROJECTS=":/srv/project")
    with pytest.raises(ConfigError, match="empty alias or path"):
        load_config(env, Path.cwd())


def test_projects_entry_empty_path_raises_config_error():
    env = _base_env(PROJECTS="main:")
    with pytest.raises(ConfigError, match="empty alias or path"):
        load_config(env, Path.cwd())


def test_projects_entry_missing_separator_direct():
    with pytest.raises(ConfigError, match="separator"):
        parse_projects("badentry", Path.cwd())


# ---------------------------------------------------------------------------
# Requirement 1.8: No PROJECTS provided -> single project "main" = cwd.
# ---------------------------------------------------------------------------

def test_no_projects_defaults_to_main_cwd_via_load_config(tmp_path):
    env = _base_env()
    del env["PROJECTS"]
    config = load_config(env, tmp_path)
    assert config.projects == {"main": tmp_path.resolve()}
    # The default project must resolve to the only available alias.
    assert config.default_project == "main"


def test_empty_projects_defaults_to_main_cwd_direct(tmp_path):
    result = parse_projects("", tmp_path)
    assert result == {"main": tmp_path.resolve()}


def test_whitespace_projects_defaults_to_main_cwd_direct(tmp_path):
    result = parse_projects("  ,  ", tmp_path)
    assert result == {"main": tmp_path.resolve()}


# ---------------------------------------------------------------------------
# Requirement 1.11: Absent bounded ints fall back to defaults 300/3500/80.
# ---------------------------------------------------------------------------

def test_absent_bounded_ints_use_defaults():
    env = _base_env()
    # None of the bounded-int keys are present.
    assert "COMMAND_TIMEOUT" not in env
    assert "OUTPUT_CHUNK_SIZE" not in env
    assert "LOG_LINES" not in env

    config = load_config(env, Path.cwd())

    assert config.command_timeout == DEFAULT_COMMAND_TIMEOUT == 300
    assert config.output_chunk_size == DEFAULT_OUTPUT_CHUNK_SIZE == 3500
    assert config.log_lines == DEFAULT_LOG_LINES == 80
