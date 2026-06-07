"""Smoke tests for project deliverables and deployment artifacts.

Feature: kiro-telegram-bot
Validates Requirement 21 (Project Deliverables and Deployment Artifacts):
- 21.1 required files are present
- 21.2 requirements.txt pins the expected dependency versions
- 21.3 .env.example declares all required configuration keys
- 21.4 README.md documents token acquisition, chat-ID discovery, VPS install,
       .env configuration, and systemd setup

These are lightweight presence/content checks against the real repository
files; they do not import or execute bot.py.
"""

import re
from pathlib import Path

import pytest

# Repository root is the parent of the tests/ directory containing this file.
REPO_ROOT = Path(__file__).resolve().parent.parent


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 21.1 Required files present
# ---------------------------------------------------------------------------

REQUIRED_FILES = [
    "bot.py",
    ".env.example",
    "requirements.txt",
    "README.md",
    "logs/.gitkeep",
]


@pytest.mark.parametrize("relative_path", REQUIRED_FILES)
def test_required_file_exists(relative_path):
    """21.1: each required deliverable file exists in the repo."""
    target = REPO_ROOT / relative_path
    assert target.is_file(), f"Missing required deliverable: {relative_path}"


# ---------------------------------------------------------------------------
# 21.2 requirements.txt pins expected versions
# ---------------------------------------------------------------------------

PINNED_DEPENDENCIES = [
    "python-telegram-bot==21.10",
    "python-dotenv==1.0.1",
]


@pytest.mark.parametrize("pin", PINNED_DEPENDENCIES)
def test_requirements_pins_dependency(pin):
    """21.2: requirements.txt pins the exact expected dependency versions."""
    contents = _read("requirements.txt")
    pinned = {
        line.strip()
        for line in contents.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert pin in pinned, (
        f"requirements.txt must pin '{pin}'. Found pins: {sorted(pinned)}"
    )


# ---------------------------------------------------------------------------
# 21.3 .env.example declares all required keys
# ---------------------------------------------------------------------------

REQUIRED_ENV_KEYS = [
    "BOT_TOKEN",
    "ALLOWED_CHAT_IDS",
    "KIRO_API_KEY",
    "PROJECTS",
    "DEFAULT_PROJECT",
    "KIRO_BIN",
    "COMMAND_TIMEOUT",
    "OUTPUT_CHUNK_SIZE",
    "LOG_LINES",
]


def _declared_env_keys(contents: str) -> set:
    """Return the set of KEY names assigned (KEY=...) in an env file,
    ignoring comment lines."""
    keys = set()
    for line in contents.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", stripped)
        if match:
            keys.add(match.group(1))
    return keys


@pytest.mark.parametrize("key", REQUIRED_ENV_KEYS)
def test_env_example_declares_key(key):
    """21.3: .env.example assigns every required configuration key."""
    declared = _declared_env_keys(_read(".env.example"))
    assert key in declared, (
        f".env.example must declare '{key}='. Declared keys: {sorted(declared)}"
    )


# ---------------------------------------------------------------------------
# 21.4 README documents the required operator topics
# ---------------------------------------------------------------------------

# Each topic maps to representative keyword groups; a topic is considered
# documented when at least one keyword from each required group is present
# (case-insensitive).
README_TOPICS = {
    "obtaining a bot token": [["botfather"], ["token"]],
    "finding a chat ID": [["chat id", "chat_id"]],
    "installing on a VPS": [["vps"], ["install", "pip install", "apt install"]],
    "configuring the .env file": [[".env"], ["configur"]],
    "running as a systemd service": [["systemd"], ["systemctl", ".service"]],
}


@pytest.mark.parametrize("topic,keyword_groups", list(README_TOPICS.items()))
def test_readme_documents_topic(topic, keyword_groups):
    """21.4: README.md documents each required deployment topic."""
    contents = _read("README.md").lower()
    for group in keyword_groups:
        assert any(keyword in contents for keyword in group), (
            f"README.md does not appear to document '{topic}'. "
            f"Expected one of {group} to be present."
        )
