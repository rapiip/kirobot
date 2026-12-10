"""Kiro Telegram Bot.

A single-file Python service that bridges Telegram messages to a logged-in
Kiro CLI installation on a VPS. An authorized user sends a Telegram command,
the bot maps it to a whitelisted Kiro CLI subcommand, runs that subcommand
non-interactively in a whitelisted project directory, captures stdout/stderr,
and returns the result to Telegram.

This module is organized as conceptual layers within a single file:
configuration, authorization, argument builders, subprocess executor, output
formatter, task/project state, command handlers, logging, and the application
bootstrap.
"""

from __future__ import annotations

import asyncio
import enum
import functools
import logging
import logging.handlers
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional, TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a hard runtime dep
    from telegram import Update
    from telegram.ext import ContextTypes

try:
    # python-dotenv is a runtime dependency; importing lazily-tolerant so the
    # configuration helpers remain importable for tests even if the package is
    # not installed in the current environment.
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - exercised only without the dependency
    load_dotenv = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
# A module-level logger is exposed so every layer can emit messages without
# reconfiguring logging at the call site. :func:`setup_logging` attaches a file
# handler writing to ``logs/bot.log`` with a timestamped, leveled formatter; it
# is called once from :func:`main` before the bot runs. Invocations,
# unauthorized attempts, and errors are emitted through this logger by the other
# layers (Requirements 19.1, 19.2), so the file handler captures all of them.
logger = logging.getLogger("kiro_telegram_bot")

# Default location of the Log_File. Both :func:`setup_logging` (which writes to
# it) and the ``/logs`` handler (which reads from it) derive their paths from
# these so the two never drift apart.
DEFAULT_LOG_DIR = Path("logs")
LOG_FILE_NAME = "bot.log"
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per rotated log file
DEFAULT_LOG_BACKUP_COUNT = 5


def setup_logging(
    log_dir: Path = DEFAULT_LOG_DIR,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> Path:
    """Configure rotating file logging to ``<log_dir>/bot.log`` for the module logger.

    Creates ``log_dir`` if it does not exist, then attaches a
    :class:`logging.handlers.RotatingFileHandler` with a timestamped, leveled
    formatter to the module-level :data:`logger` and sets its level to ``INFO``
    so invocations, unauthorized attempts, and errors recorded by the other
    layers are captured in the Log_File (Requirements 19.1, 19.2). Calling this
    more than once with the same destination does not add duplicate handlers.
    Returns the resolved path of the log file.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / LOG_FILE_NAME

    handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    # Avoid attaching a second handler for the same destination if setup_logging
    # is invoked more than once (e.g. across tests or a re-init).
    target = os.path.abspath(str(log_file))
    for existing in logger.handlers:
        if (
            isinstance(existing, logging.FileHandler)
            and os.path.abspath(getattr(existing, "baseFilename", "")) == target
        ):
            logger.setLevel(logging.INFO)
            return log_file

    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return log_file


def tail_lines(lines_or_text, n: int) -> list[str]:
    """Return the last ``n`` lines of the input, in their original order.

    ``lines_or_text`` may be either a single string (split into lines on
    newlines) or an already-split sequence of line strings. At most ``n`` lines
    are returned, and they are exactly the final lines of the input preserving
    their original order (design Property 15). A non-positive ``n`` yields an
    empty list. This function is pure (no filesystem access) so the property
    test (Task 10.2) can exercise it directly.

    Requirements: 19.3
    """
    if isinstance(lines_or_text, str):
        lines = lines_or_text.splitlines()
    else:
        lines = list(lines_or_text)
    if n <= 0:
        return []
    return lines[-n:]


def read_log_tail(path: Path, n: int) -> list[str]:
    """Return the last ``n`` lines of the log file at ``path``.

    Reads the file when it exists and delegates to :func:`tail_lines` for the
    pure tail logic. When the file does not exist or is empty (no lines), an
    empty list is returned so the ``/logs`` handler can report that no log
    content is available (Requirement 19.4).

    Requirements: 19.3, 19.4
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError, OSError):
        return []
    return tail_lines(text, n)


# ---------------------------------------------------------------------------
# Configuration layer
# ---------------------------------------------------------------------------

# Default values for the bounded integer settings (Requirement 1.11).
DEFAULT_COMMAND_TIMEOUT = 300
DEFAULT_OUTPUT_CHUNK_SIZE = 3500
DEFAULT_LOG_LINES = 80
DEFAULT_RATE_LIMIT_SECONDS = 3
DEFAULT_CONFIRM_TTL_SECONDS = 60

# Valid ranges for the bounded integer settings (Requirement 1.10).
COMMAND_TIMEOUT_RANGE = (1, 3600)
OUTPUT_CHUNK_SIZE_RANGE = (1, 4096)
LOG_LINES_RANGE = (1, 10000)
RATE_LIMIT_SECONDS_RANGE = (0, 3600)
CONFIRM_TTL_SECONDS_RANGE = (10, 600)


class ConfigError(Exception):
    """Raised on any invalid/missing configuration; aborts startup."""


@dataclass(frozen=True)
class Config:
    """Immutable startup configuration.

    Created once at startup and read by all components.
    """

    bot_token: str
    allowed_chat_ids: set[int]
    projects: dict[str, Path]  # alias -> absolute resolved path
    default_project: str
    kiro_bin: str
    command_timeout: int  # 1..3600, default 300
    output_chunk_size: int  # 1..4096, default 3500
    log_lines: int  # 1..10000, default 80
    rate_limit_seconds: int = 0
    confirm_high_risk: bool = False
    confirm_ttl_seconds: int = DEFAULT_CONFIRM_TTL_SECONDS


def parse_allowed_chat_ids(raw: str) -> set[int]:
    """Parse the ``ALLOWED_CHAT_IDS`` value into a set of integer chat IDs.

    Splits on ``,``, trims each entry, drops empty entries, and converts each
    remaining entry with ``int()``. A non-integer entry raises ``ConfigError``
    naming the offending entry. Zero resulting IDs raises ``ConfigError``.

    Requirements: 1.3, 1.4, 1.5
    """
    raw = raw or ""
    result: set[int] = set()
    for entry in raw.split(","):
        trimmed = entry.strip()
        if not trimmed:
            continue
        try:
            result.add(int(trimmed))
        except ValueError:
            raise ConfigError(
                f"ALLOWED_CHAT_IDS contains an invalid chat ID: {trimmed!r}"
            )
    if not result:
        raise ConfigError(
            "ALLOWED_CHAT_IDS resolves to zero valid chat IDs; "
            "no authorized chats are configured."
        )
    return result


def parse_projects(raw: str, cwd: Path) -> dict[str, Path]:
    """Parse the ``PROJECTS`` value into a mapping of alias -> resolved path.

    Splits on ``,``, trims each entry, and drops empty entries. Each entry must
    contain ``:``; it is split on the first ``:`` into ``alias`` and ``path``,
    and both trimmed parts must be non-empty or ``ConfigError`` names the entry.
    Each path is stored as ``Path(path).expanduser().resolve()``. When no valid
    entries are provided, returns ``{"main": cwd.resolve()}``.

    Requirements: 1.6, 1.7, 1.8
    """
    raw = raw or ""
    projects: dict[str, Path] = {}
    for entry in raw.split(","):
        trimmed = entry.strip()
        if not trimmed:
            continue
        if ":" not in trimmed:
            raise ConfigError(
                f"PROJECTS entry is missing the 'alias:path' separator: {trimmed!r}"
            )
        alias_part, path_part = trimmed.split(":", 1)
        alias = alias_part.strip()
        path = path_part.strip()
        if not alias or not path:
            raise ConfigError(
                f"PROJECTS entry has an empty alias or path: {trimmed!r}"
            )
        projects[alias] = Path(path).expanduser().resolve()
    if not projects:
        return {"main": cwd.resolve()}
    return projects


def parse_bounded_int(
    raw: Optional[str], *, name: str, default: int, low: int, high: int
) -> int:
    """Parse a bounded positive integer setting.

    When ``raw`` is absent (``None``), returns ``default``. Otherwise the value
    must parse as an integer and fall within ``[low, high]``; if not, raises
    ``ConfigError`` naming the offending value.

    Requirements: 1.10, 1.11, 1.12
    """
    if raw is None:
        return default
    trimmed = raw.strip()
    if not trimmed:
        # Treat an empty/whitespace-only value as absent and apply the default.
        return default
    try:
        value = int(trimmed)
    except ValueError:
        raise ConfigError(
            f"{name} must be an integer between {low} and {high}, "
            f"got {trimmed!r}"
        )
    if value < low or value > high:
        raise ConfigError(
            f"{name} must be between {low} and {high}, got {value}"
        )
    return value


def parse_bool_setting(raw: Optional[str], *, name: str, default: bool) -> bool:
    """Parse a boolean environment setting."""
    if raw is None:
        return default
    trimmed = raw.strip().lower()
    if not trimmed:
        return default
    if trimmed in {"1", "true", "yes", "on"}:
        return True
    if trimmed in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def load_config(env: Mapping[str, str], cwd: Path) -> Config:
    """Load and validate the full configuration from an environment mapping.

    All validation occurs here before the Telegram application starts. Any
    invalid value raises ``ConfigError`` identifying the offending setting.

    Requirements: 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 1.11, 1.12
    """
    # BOT_TOKEN (Requirement 1.2).
    bot_token = (env.get("BOT_TOKEN") or "").strip()
    if not bot_token:
        raise ConfigError(
            "BOT_TOKEN is missing or empty; set it in the .env file."
        )

    # ALLOWED_CHAT_IDS (Requirements 1.3, 1.4, 1.5).
    allowed_chat_ids = parse_allowed_chat_ids(env.get("ALLOWED_CHAT_IDS", ""))

    # PROJECTS (Requirements 1.6, 1.7, 1.8).
    projects = parse_projects(env.get("PROJECTS", ""), cwd)

    # DEFAULT_PROJECT (Requirement 1.9): fall back to the first alias when the
    # configured value is not a known alias.
    configured_default = (env.get("DEFAULT_PROJECT") or "").strip()
    if configured_default in projects:
        default_project = configured_default
    else:
        default_project = next(iter(projects))

    # KIRO_BIN: default to "kiro-cli" when not provided.
    kiro_bin = (env.get("KIRO_BIN") or "").strip() or "kiro-cli"

    # Bounded integers (Requirements 1.10, 1.11, 1.12).
    command_timeout = parse_bounded_int(
        env.get("COMMAND_TIMEOUT"),
        name="COMMAND_TIMEOUT",
        default=DEFAULT_COMMAND_TIMEOUT,
        low=COMMAND_TIMEOUT_RANGE[0],
        high=COMMAND_TIMEOUT_RANGE[1],
    )
    output_chunk_size = parse_bounded_int(
        env.get("OUTPUT_CHUNK_SIZE"),
        name="OUTPUT_CHUNK_SIZE",
        default=DEFAULT_OUTPUT_CHUNK_SIZE,
        low=OUTPUT_CHUNK_SIZE_RANGE[0],
        high=OUTPUT_CHUNK_SIZE_RANGE[1],
    )
    log_lines = parse_bounded_int(
        env.get("LOG_LINES"),
        name="LOG_LINES",
        default=DEFAULT_LOG_LINES,
        low=LOG_LINES_RANGE[0],
        high=LOG_LINES_RANGE[1],
    )
    rate_limit_seconds = parse_bounded_int(
        env.get("RATE_LIMIT_SECONDS"),
        name="RATE_LIMIT_SECONDS",
        default=DEFAULT_RATE_LIMIT_SECONDS,
        low=RATE_LIMIT_SECONDS_RANGE[0],
        high=RATE_LIMIT_SECONDS_RANGE[1],
    )
    confirm_high_risk = parse_bool_setting(
        env.get("CONFIRM_HIGH_RISK"),
        name="CONFIRM_HIGH_RISK",
        default=True,
    )
    confirm_ttl_seconds = parse_bounded_int(
        env.get("CONFIRM_TTL_SECONDS"),
        name="CONFIRM_TTL_SECONDS",
        default=DEFAULT_CONFIRM_TTL_SECONDS,
        low=CONFIRM_TTL_SECONDS_RANGE[0],
        high=CONFIRM_TTL_SECONDS_RANGE[1],
    )

    return Config(
        bot_token=bot_token,
        allowed_chat_ids=allowed_chat_ids,
        projects=projects,
        default_project=default_project,
        kiro_bin=kiro_bin,
        command_timeout=command_timeout,
        output_chunk_size=output_chunk_size,
        log_lines=log_lines,
        rate_limit_seconds=rate_limit_seconds,
        confirm_high_risk=confirm_high_risk,
        confirm_ttl_seconds=confirm_ttl_seconds,
    )


def load_config_from_env() -> Config:
    """Load ``.env`` via python-dotenv and build the validated configuration.

    Requirement 1.1: configuration values are loaded from the ``.env`` file
    using python-dotenv. Validation failures raise ``ConfigError``.
    """
    if load_dotenv is not None:
        load_dotenv()
    return load_config(os.environ, Path.cwd())


# ---------------------------------------------------------------------------
# Authorization layer
# ---------------------------------------------------------------------------
#
# A ``require_authorized`` decorator wraps every command handler. It resolves
# the sender chat ID, checks membership in the configured ``allowed_chat_ids``
# set, logs rejected attempts, and only then forwards to the handler.
#
# ``get_chat_id`` and ``is_authorized`` are kept pure and free of Telegram
# side effects so they can be exercised directly by the property tests
# (design Property 5).

# Module-level reference to the active configuration. It is populated at
# startup by ``set_config`` (called from ``main`` after ``load_config``). The
# decorator reads ``allowed_chat_ids`` from this reference so handlers do not
# need the config threaded through their signatures.
_config: Optional[Config] = None


def set_config(config: Config) -> None:
    """Install the active configuration for module-level access.

    Called once at startup after ``load_config`` so the authorization layer
    (and later layers) can read configuration without threading it through
    every call site.
    """
    global _config
    _config = config


def get_config() -> Config:
    """Return the active configuration, raising if it has not been installed."""
    if _config is None:
        raise RuntimeError(
            "Configuration has not been loaded; call set_config() first."
        )
    return _config


def get_chat_id(update: "Update") -> Optional[int]:
    """Resolve the sender chat ID from a Telegram update.

    Returns the numeric chat ID when it can be determined from the update's
    ``effective_chat``, otherwise ``None``. This function performs no Telegram
    side effects so it is safe to use in pure-logic tests.

    Requirement 2.1
    """
    if update is None:
        return None
    effective_chat = getattr(update, "effective_chat", None)
    if effective_chat is None:
        return None
    chat_id = getattr(effective_chat, "id", None)
    if chat_id is None:
        return None
    try:
        return int(chat_id)
    except (TypeError, ValueError):
        return None


def is_authorized(chat_id: Optional[int], allowed: set[int]) -> bool:
    """Decide whether a chat ID is authorized.

    Returns ``False`` when ``chat_id`` is ``None``, when ``allowed`` is empty,
    or when ``chat_id`` is not a member of ``allowed``; ``True`` otherwise.
    Pure function with no side effects (design Property 5).

    Requirements: 2.2, 2.3, 2.4, 2.6
    """
    if chat_id is None:
        return False
    if not allowed:
        return False
    return chat_id in allowed


def require_authorized(
    handler: Callable[["Update", "ContextTypes.DEFAULT_TYPE"], Awaitable[None]],
) -> Callable[["Update", "ContextTypes.DEFAULT_TYPE"], Awaitable[None]]:
    """Decorator that gates a command handler behind the chat-ID whitelist.

    On an authorized request the wrapped handler is awaited normally
    (Requirement 2.6). On rejection the handler body never runs; instead the
    sender receives an unauthorized notice (including the chat ID when known)
    and the rejected attempt is recorded to the log (Requirements 2.2-2.5).
    """

    @functools.wraps(handler)
    async def wrapper(
        update: "Update", context: "ContextTypes.DEFAULT_TYPE"
    ) -> None:
        allowed = get_config().allowed_chat_ids
        chat_id = get_chat_id(update)
        if not is_authorized(chat_id, allowed):
            await _reject_unauthorized(update, chat_id)
            return
        await handler(update, context)

    return wrapper


async def _reject_unauthorized(update: "Update", chat_id: Optional[int]) -> None:
    """Reply with an unauthorized notice and record the rejected attempt.

    The chat ID is included in both the reply and the audit log when known so
    an operator can whitelist the sender (Requirements 2.3, 2.5). When the chat
    ID cannot be determined the notice omits it (Requirement 2.2).
    """
    if chat_id is not None:
        logger.warning("Unauthorized command attempt from chat ID %s", chat_id)
        notice = (
            f"Unauthorized. Your chat ID is {chat_id}. "
            "Ask the operator to add it to ALLOWED_CHAT_IDS."
        )
    else:
        logger.warning("Unauthorized command attempt from an unknown chat ID")
        notice = "Unauthorized. Your chat ID could not be determined."

    message = getattr(update, "effective_message", None) if update else None
    if message is not None:
        try:
            await message.reply_text(notice)
        except Exception:  # pragma: no cover - defensive; never crash on reply
            logger.exception("Failed to send unauthorized notice")


# ---------------------------------------------------------------------------
# Argument builder layer
# ---------------------------------------------------------------------------
#
# These builders translate a user request into the argument list that follows
# the Kiro binary on the command line. The executor prepends ``[kiro_bin]``;
# each builder returns only the args *after* the binary.
#
# The central injection defense lives here: every user-supplied value
# (``prompt``, ``tools``, ``session_id``) is placed as a *discrete list
# element*, never interpolated into a flag string. Because the executor uses
# ``asyncio.create_subprocess_exec`` (no shell), discrete elements cannot be
# reinterpreted as additional flags, separators, or shell metacharacters.
#
# The fixed subcommand and flag fragments are defined once as module-level
# constants so a future Requirement-22 correction (e.g. a renamed flag) only
# needs to touch this single location. All builders are pure functions with
# no side effects so they can be exercised directly by Properties 6, 7, and 8.

# Fixed (non-user) command fragments. Centralizing them here is the single
# reconciliation point required by Requirement 22.
_CHAT_SUBCOMMAND = "chat"
_FLAG_NO_INTERACTIVE = "--no-interactive"
_FLAG_WRAP = "--wrap"
_WRAP_NEVER = "never"
_FLAG_TRUST_ALL_TOOLS = "--trust-all-tools"
_FLAG_TRUST_TOOLS = "--trust-tools"
_FLAG_RESUME_ID = "--resume-id"

# The fixed prefix shared by every chat-style invocation. Building from this
# list guarantees the non-interactive flag and chat subcommand are constructed
# in exactly one place.
_CHAT_PREFIX = [_CHAT_SUBCOMMAND, _FLAG_NO_INTERACTIVE]


def build_run_args(prompt: str) -> list[str]:
    """Build the argument list for ``/run`` (non-interactive chat).

    Returns ``["chat", "--no-interactive", "--wrap", "never", prompt]``. The
    ``prompt`` is appended as a single discrete element so shell metacharacters
    inside it are never reinterpreted.

    Requirements: 6.1, 18.1, 18.2
    """
    return [*_CHAT_PREFIX, _FLAG_WRAP, _WRAP_NEVER, prompt]


def build_trusted_args(prompt: str) -> list[str]:
    """Build the argument list for ``/runtrusted`` (full-trust chat).

    Returns
    ``["chat", "--no-interactive", "--trust-all-tools", "--wrap", "never", prompt]``.
    The ``prompt`` is a single discrete element.

    Requirements: 7.1, 18.1, 18.2
    """
    return [*_CHAT_PREFIX, _FLAG_TRUST_ALL_TOOLS, _FLAG_WRAP, _WRAP_NEVER, prompt]


def build_tools_args(tools: str, prompt: str) -> list[str]:
    """Build the argument list for ``/runtools`` (scoped-trust chat).

    Returns
    ``["chat", "--no-interactive", "--trust-tools", tools, "--wrap", "never", prompt]``.
    Both ``tools`` and ``prompt`` are placed as discrete elements; ``tools`` is
    the comma-separated list of real Kiro tool names (e.g. ``fs_read,fs_write``).

    Requirements: 8.1, 18.1, 18.2
    """
    return [
        *_CHAT_PREFIX,
        _FLAG_TRUST_TOOLS,
        tools,
        _FLAG_WRAP,
        _WRAP_NEVER,
        prompt,
    ]


def build_resume_args(session_id: str, prompt: str) -> list[str]:
    """Build the argument list for ``/resume`` (resume an existing session).

    Returns
    ``["chat", "--no-interactive", "--resume-id", session_id, "--wrap", "never", prompt]``.
    Both ``session_id`` and ``prompt`` are placed as discrete elements.

    Requirements: 9.1, 18.1, 18.2
    """
    return [
        *_CHAT_PREFIX,
        _FLAG_RESUME_ID,
        session_id,
        _FLAG_WRAP,
        _WRAP_NEVER,
        prompt,
    ]


def parse_pipe_args(raw: str) -> tuple[str, str]:
    """Split a combined ``<left> | <right>`` argument on the first ``|`` only.

    Splits ``raw`` on the *first* ``|`` and trims both sides. When ``raw``
    contains no ``|``, returns ``(raw.strip(), "")``. Because only the first
    separator is used, any ``|`` appearing in the right-hand portion (e.g. a
    prompt) is preserved intact.

    Used by ``/runtools`` (``<tools> | <prompt>``) and ``/resume``
    (``<session_id> | <prompt>``).

    Requirements: 8.1, 9.1, 10.2, 12.1, 18.1, 18.2
    """
    raw = raw or ""
    left, separator, right = raw.partition("|")
    if not separator:
        return raw.strip(), ""
    return left.strip(), right.strip()


# ---------------------------------------------------------------------------
# Subprocess executor layer
# ---------------------------------------------------------------------------
#
# This layer runs a fully-built argument list as a child process without a
# system shell (``asyncio.create_subprocess_exec``), enforces the configured
# command timeout, and suppresses colored output by adjusting the child
# environment. It returns the raw ``(exit_code, stdout, stderr)`` so the
# output formatter (Task 5.1) can normalize and chunk it.
#
# Security note (Requirement 18.1): the executor never constructs a shell
# string. The argument list produced by the builder layer is passed straight
# to ``create_subprocess_exec`` so user values remain discrete arguments.


class CommandTimeout(Exception):
    """Raised when a Kiro_CLI invocation exceeds the configured timeout.

    Carries the timeout duration (in seconds) so the handler layer can report
    it in the timeout notice (Requirements 16.2, 6.6, 8.6).
    """

    def __init__(self, timeout: int) -> None:
        self.timeout = timeout
        super().__init__(
            f"Command timed out after {timeout} seconds"
        )


async def _kill_and_reap_process(process: "asyncio.subprocess.Process") -> None:
    """Kill a child process when still running, then wait until it exits."""
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:  # pragma: no cover - already exited
            pass
    await process.wait()


def build_child_env(base: Mapping[str, str]) -> dict[str, str]:
    """Build the child-process environment with colored output disabled.

    Copies ``base`` and forces ``NO_COLOR=1`` and ``KIRO_LOG_NO_COLOR=1`` while
    also forcing terminal color variables to plain values. Every other entry is
    preserved. This is a pure function (no reads of the ambient process
    environment, no mutation of ``base``) so it can be exercised directly by
    Property 14.

    Requirements: 18.4
    """
    env = dict(base)
    env["NO_COLOR"] = "1"
    env["KIRO_LOG_NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    env["CLICOLOR"] = "0"
    env["CLICOLOR_FORCE"] = "0"
    return env


async def run_process(
    args: list[str], cwd: Path, timeout: int
) -> tuple[int, str, str]:
    """Run ``args`` as a child process without a shell and capture its output.

    Launches the process with ``asyncio.create_subprocess_exec`` (never a
    system shell), with stdout and stderr captured via pipes and the child
    environment produced by :func:`build_child_env`. The timeout is enforced
    with ``asyncio.wait_for`` around ``process.communicate()``. On timeout or
    task cancellation the child is killed and reaped before the timeout or
    cancellation is surfaced, so no child is left running.

    Returns ``(exit_code, stdout, stderr)`` with the byte streams decoded to
    ``str``.

    Requirements: 16.1, 16.2, 18.1, 18.4
    """
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=build_child_env(os.environ),
    )

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )
    except asyncio.CancelledError:
        await _kill_and_reap_process(process)
        raise
    except (asyncio.TimeoutError, TimeoutError):
        # Kill the lingering child and reap it so no zombie/running process
        # remains, then surface the timeout to the handler layer.
        await _kill_and_reap_process(process)
        raise CommandTimeout(timeout)

    exit_code = process.returncode if process.returncode is not None else -1
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    return exit_code, stdout, stderr


async def run_kiro(
    kiro_args: list[str], cwd: Path, timeout: int
) -> "ExecResult":
    """Run a Kiro_CLI invocation: prepend the configured binary, then execute.

    Prepends the configured ``kiro_bin`` to ``kiro_args`` (the argument list
    produced by the builder layer, i.e. everything *after* the binary) and
    delegates to :func:`run_process`. The captured ``(exit_code, stdout,
    stderr)`` is normalized by :func:`normalize_output` into a single combined
    string and returned as an :class:`ExecResult`, so handlers receive a uniform
    result regardless of which stream carried the content.

    The actual subprocess execution lives entirely in :func:`run_process`; this
    wrapper only prepends the binary and normalizes the captured streams (no
    execution logic is duplicated here).

    Requirements: 16.1, 16.2, 17.4, 17.5, 18.1, 18.3, 18.4
    """
    args = [get_config().kiro_bin, *kiro_args]
    exit_code, stdout, stderr = await run_process(args, cwd, timeout)
    return ExecResult(exit_code=exit_code, output=normalize_output(stdout, stderr))


# ---------------------------------------------------------------------------
# Output formatter layer
# ---------------------------------------------------------------------------
#
# This layer turns the raw captured output of a Kiro invocation into the text
# the user actually receives. It has three concerns:
#
#   * ``normalize_output`` combines stdout and stderr into one clean string.
#   * ``chunk_output`` splits long text into Telegram-sized pieces losslessly.
#   * ``send_output`` is the only effectful function; it prefixes the exit code
#     and dispatches each chunk as a separate Telegram reply.
#
# ``normalize_output`` and ``chunk_output`` are kept pure (no Telegram or other
# side effects) so they can be exercised directly by Properties 9 and 10.

# Placeholder used when an invocation produced no meaningful output, so the
# user always receives a reply (Requirement 17.3).
NO_OUTPUT_PLACEHOLDER = "(no output)"

# ANSI escape and terminal control sequences commonly emitted by interactive
# CLIs. Telegram renders these as visible fragments such as "[0m" or "[?25l",
# so strip them before chunking output for replies.
ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1B\][^\x07]*(?:\x07|\x1B\\)|\x1B[@-_][0-?]*[ -/]*[@-~]|\x9B[0-?]*[ -/]*[@-~])"
)
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
VISIBLE_ANSI_FRAGMENT_RE = re.compile(
    r"(?:\[\??\d+(?:;\d+)*[@-~]|\[[A-Za-z](?=\s|$|>|-|\[))"
)


def sanitize_output(text: str) -> str:
    """Remove terminal formatting and low-value status noise from CLI output."""
    cleaned = ANSI_ESCAPE_RE.sub("", text or "")
    cleaned = CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = VISIBLE_ANSI_FRAGMENT_RE.sub("", cleaned)

    kept_lines: list[str] = []
    blank_seen = 0
    for raw_line in cleaned.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()

        if "<｜DSML｜function_calls" in stripped:
            continue
        if stripped.startswith("Introspecting to get you the right information"):
            continue
        if stripped.startswith("- Completed in "):
            continue
        if stripped.startswith("▸ Credits:") or stripped.startswith("Credits:"):
            continue

        if not stripped:
            blank_seen += 1
            if blank_seen <= 1:
                kept_lines.append("")
            continue

        blank_seen = 0
        kept_lines.append(line)

    return "\n".join(kept_lines).strip()


@dataclass
class ExecResult:
    """The outcome of a Kiro_CLI invocation.

    ``exit_code`` is the process exit status and ``output`` is the combined,
    normalized stdout+stderr text produced by :func:`normalize_output`.
    """

    exit_code: int
    output: str  # combined/normalized text


def normalize_output(stdout: str, stderr: str) -> str:
    """Combine captured stdout and stderr into one normalized text block.

    Each stream is stripped of terminal escape/control sequences and low-value
    status chatter, then trailing whitespace is removed so blank padding does
    not bloat the reply. When both streams carry content they are joined with a
    single blank line and the stderr section is labeled so the user can tell
    where it came from. When only one stream has content, that content is
    returned on its own; when neither does, an empty string is returned (the
    empty case is turned into a placeholder downstream by :func:`chunk_output`
    / :func:`send_output`).

    Requirements: 17.3, 17.4, 17.5
    """
    out = sanitize_output(stdout)
    err = sanitize_output(stderr)

    if out and err:
        return f"{out}\n\n[stderr]\n{err}"
    if out:
        return out
    if err:
        return err
    return ""


def chunk_output(text: str, chunk_size: int) -> list[str]:
    """Split ``text`` into sequential pieces no longer than ``chunk_size``.

    The chunking is *lossless and bounded*: every chunk has length at most
    ``chunk_size`` and concatenating the returned chunks in order reproduces
    ``text`` exactly. When ``text`` fits within ``chunk_size`` a single chunk is
    returned. Empty or whitespace-only ``text`` yields a single placeholder
    chunk (``NO_OUTPUT_PLACEHOLDER``) so the caller always has something to send
    (Requirement 17.3).

    ``chunk_size`` must be at least 1 (guaranteed by configuration validation).

    Requirements: 17.1, 17.2, 17.3
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be at least 1")

    # Empty/blank text -> single placeholder chunk. The placeholder is the
    # text we send; it is not subject to the losslessness contract because
    # there is no meaningful original content to preserve.
    if not text or not text.strip():
        return [NO_OUTPUT_PLACEHOLDER]

    # Non-empty text: slice into sequential, bounded pieces whose concatenation
    # equals the original text exactly.
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


async def send_output(
    update: "Update", result: "ExecResult", chunk_size: int
) -> None:
    """Send a Kiro invocation result to the user as one or more replies.

    The reply always surfaces the exit code together with the output
    (Requirements 17.4, 17.5). The normalized output is chunked with
    :func:`chunk_output`; when it splits into more than one chunk each reply is
    labeled with its position in the sequence (``i/total``) so the user can
    reassemble long output (Requirement 17.2). When the output is empty the
    placeholder is sent instead (Requirement 17.3). Each chunk is sent as a
    separate Telegram reply.

    Requirements: 17.1, 17.2, 17.3, 17.4, 17.5
    """
    chunks = chunk_output(result.output, chunk_size)
    total = len(chunks)

    message = getattr(update, "effective_message", None) if update else None
    if message is None:
        return

    for index, chunk in enumerate(chunks, start=1):
        if total > 1:
            header = f"[exit {result.exit_code}] ({index}/{total})"
        else:
            header = f"[exit {result.exit_code}]"
        await message.reply_text(f"{header}\n{chunk}")


# ---------------------------------------------------------------------------
# Task manager and project resolution layer
# ---------------------------------------------------------------------------
#
# This layer tracks per-chat runtime state: the active project alias and the
# at-most-one running execution task for that chat. State lives in an in-memory
# ``dict[int, UserState]`` keyed by chat ID; it is not persisted, so it resets
# on restart.
#
# Three concerns are kept separable and (mostly) pure so they can be exercised
# directly by the property tests:
#
#   * ``is_task_running`` is the concurrency-guard predicate (Property 11).
#   * ``set_project`` performs the ``/setproject`` decision; the whitelist
#     membership check is separable from the path-existence check so the pure
#     part can be reasoned about (Property 12). The path-existence check uses
#     ``Path.exists`` so tests can mock the filesystem.
#   * ``get_project_dir`` always returns a path that originates from the
#     whitelist, even if the active alias is somehow not present, by falling
#     back to a whitelisted path (Property 13 / Requirement 18.3).


@dataclass
class UserState:
    """Per-chat runtime state.

    ``project_alias`` is the alias of the sender's active project (defaults to
    ``Config.default_project`` when the state is first created). ``current_task``
    is the optional in-flight execution task used by the concurrency guard,
    ``/queue``, and ``/cancel``. ``last_exec_time`` tracks the monotonic
    timestamp of the most recent execution command for per-chat rate limiting.
    """

    project_alias: str
    current_task: Optional[asyncio.Task] = None
    last_exec_time: Optional[float] = None


# In-memory per-chat state, keyed by chat ID. Not persisted; resets on restart.
_user_states: dict[int, UserState] = {}


def check_rate_limit(
    state: UserState, cooldown_seconds: float, now: Optional[float] = None
) -> float:
    """Return remaining cooldown seconds (>0) if rate-limited, else 0.0."""
    if cooldown_seconds <= 0 or state.last_exec_time is None:
        return 0.0
    current = time.monotonic() if now is None else now
    remaining = cooldown_seconds - (current - state.last_exec_time)
    return remaining if remaining > 0 else 0.0


def record_rate_limit(state: UserState, now: Optional[float] = None) -> None:
    """Record the timestamp of an execution command for rate limiting."""
    state.last_exec_time = time.monotonic() if now is None else now


@dataclass
class PendingConfirmation:
    """Pending 2-step inline keyboard confirmation for high-risk commands."""

    token: str
    chat_id: int
    action: str  # "runtrusted" | "delete_session"
    args: tuple[str, ...]
    expires_at: float


_MAX_PENDING_CONFIRMATIONS = 200
_pending_confirmations: dict[str, PendingConfirmation] = {}


def prune_expired_confirmations(now: Optional[float] = None) -> int:
    """Remove expired confirmation tokens and return count removed."""
    current = time.monotonic() if now is None else now
    expired = [
        tok for tok, item in _pending_confirmations.items() if current > item.expires_at
    ]
    for tok in expired:
        _pending_confirmations.pop(tok, None)
    return len(expired)


def create_pending_confirmation(
    chat_id: int,
    action: str,
    args: tuple[str, ...],
    *,
    ttl_seconds: int = DEFAULT_CONFIRM_TTL_SECONDS,
    now: Optional[float] = None,
) -> PendingConfirmation:
    """Create and store a bounded pending confirmation token."""
    current = time.monotonic() if now is None else now
    prune_expired_confirmations(current)
    while len(_pending_confirmations) >= _MAX_PENDING_CONFIRMATIONS:
        oldest_key = next(iter(_pending_confirmations))
        _pending_confirmations.pop(oldest_key, None)

    token = secrets.token_urlsafe(9)
    pending = PendingConfirmation(
        token=token,
        chat_id=chat_id,
        action=action,
        args=args,
        expires_at=current + ttl_seconds,
    )
    _pending_confirmations[token] = pending
    return pending


def build_confirmation_keyboard(token: str):
    """Build an InlineKeyboardMarkup with Confirm and Cancel buttons."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "\u2705 Confirm", callback_data=f"confirm:{token}"
                ),
                InlineKeyboardButton(
                    "\u274c Cancel", callback_data=f"cancel:{token}"
                ),
            ]
        ]
    )


def get_state(chat_id: int) -> UserState:
    """Return the :class:`UserState` for ``chat_id``, creating it if needed.

    A newly created state defaults its active project to
    ``Config.default_project`` (Requirement 15.4 / design Data Models). The
    same instance is returned on subsequent calls so a chat's active project
    and running task persist across commands within a process lifetime.
    """
    state = _user_states.get(chat_id)
    if state is None:
        state = UserState(project_alias=get_config().default_project)
        _user_states[chat_id] = state
    return state


def is_task_running(state: UserState) -> bool:
    """Return whether ``state`` has an in-flight (not-done) execution task.

    Pure predicate used by the concurrency guard so a second execution command
    is rejected while one is already running (Property 11).

    Requirements: 6.3, 7.4, 8.3, 9.3, 15.4
    """
    return state.current_task is not None and not state.current_task.done()


def is_whitelisted_alias(alias: str, projects: Mapping[str, Path]) -> bool:
    """Return whether ``alias`` is a member of the projects whitelist.

    Kept as a small pure predicate, separate from any filesystem check, so the
    whitelist-membership decision can be reasoned about directly (Property 12).
    """
    return alias in projects


class SetProjectResult(enum.Enum):
    """Outcome of a :func:`set_project` attempt.

    The reason is surfaced so the ``/setproject`` handler (Task 9.1) can craft
    the right reply:

      * ``OK`` -- the active project was changed; confirm the change
        (Requirement 14.3).
      * ``NOT_IN_WHITELIST`` -- the alias is not in the whitelist; the handler
        directs the user to ``/projects`` (Requirement 14.5).
      * ``PATH_MISSING`` -- the alias is whitelisted but its path does not exist
        on disk; the handler reports the missing path (Requirement 14.6).
    """

    OK = "ok"
    NOT_IN_WHITELIST = "not_in_whitelist"
    PATH_MISSING = "path_missing"

    @property
    def ok(self) -> bool:
        """Convenience flag: ``True`` only for a successful change."""
        return self is SetProjectResult.OK


def set_project(state: UserState, alias: str) -> SetProjectResult:
    """Set ``state``'s active project to ``alias`` when it is valid.

    The active project is updated only when both conditions hold:

      1. ``alias`` is present in the configured projects whitelist
         (membership check; Requirement 14.5), and
      2. the whitelisted path for that alias exists on disk
         (existence check via ``Path.exists``; Requirement 14.6).

    Returns a :class:`SetProjectResult` indicating the outcome and its reason so
    the handler layer can craft the right reply. On success the function mutates
    ``state.project_alias``; on either failure ``state`` is left unchanged. The
    two checks are kept separable (the pure :func:`is_whitelisted_alias`
    membership decision vs. the mockable ``Path.exists`` filesystem check) so
    the whitelist decision is testable independently (Property 12).

    Requirements: 14.3, 14.5, 14.6
    """
    projects = get_config().projects
    if not is_whitelisted_alias(alias, projects):
        return SetProjectResult.NOT_IN_WHITELIST
    if not projects[alias].exists():
        return SetProjectResult.PATH_MISSING
    state.project_alias = alias
    return SetProjectResult.OK


def get_project_dir(state: UserState) -> Path:
    """Return the whitelisted working directory for ``state``'s active project.

    Returns the whitelisted path mapped to ``state.project_alias``. If the
    active alias is somehow not present in the whitelist, falls back to a
    whitelisted path (the default project's path, or any whitelisted path) so
    the working directory ALWAYS originates from the whitelist (Property 13).

    Requirements: 18.3
    """
    projects = get_config().projects
    alias = state.project_alias
    if alias in projects:
        return projects[alias]
    # Fall back to a guaranteed-whitelisted path so the cwd never escapes the
    # whitelist (Requirement 18.3). Prefer the configured default project; if
    # that is also missing for any reason, use any whitelisted path.
    default_alias = get_config().default_project
    if default_alias in projects:
        return projects[default_alias]
    return next(iter(projects.values()))


# ---------------------------------------------------------------------------
# Read-only command handlers
# ---------------------------------------------------------------------------
#
# These handlers cover the fixed-argument, read-only Kiro_CLI commands. Each is
# decorated with ``@require_authorized`` so only whitelisted chats reach the
# body. Every handler follows the same shape:
#
#   1. resolve the Active_Project working directory from the sender's state,
#   2. build the fixed Kiro argument list (everything after ``kiro_bin``),
#   3. run the invocation via :func:`run_kiro` (which prepends the binary),
#   4. relay the result with :func:`send_output`.
#
# Logging, timeout handling, and generic error handling are centralized in
# :func:`_run_readonly_command` so each handler stays a thin declaration of its
# argument list. Read-only commands are short-lived and intentionally outside
# the per-user execution lock that guards ``/run``-style commands.
#
# Requirements: 5.1, 5.2, 10.1, 10.2, 10.3, 11.1, 11.2, 11.3, 12.1, 12.2,
# 13.1, 13.2, 16.2, 18.3, 19.1, 20.2


async def _run_readonly_command(
    update: "Update", command: str, kiro_args: list[str]
) -> None:
    """Run a fixed-argument read-only Kiro invocation and relay its result.

    Resolves the sender's Active_Project directory (always a whitelisted path
    via :func:`get_project_dir`; Requirement 18.3), logs the invocation together
    with that directory (Requirement 19.1), runs ``kiro_args`` through
    :func:`run_kiro` under the configured ``command_timeout``, and relays the
    captured output with :func:`send_output`.

    A :class:`CommandTimeout` produces a timeout notice that includes the
    duration (Requirement 16.2); any other exception raised by the invocation
    produces a descriptive error reply (Requirement 20.2). Neither case is
    re-raised so a single failed command never crashes the Bot.
    """
    config = get_config()
    chat_id = get_chat_id(update)
    cwd = get_project_dir(get_state(chat_id))

    logger.info(
        "Invoking Kiro for %s (chat %s) in project directory %s: %s",
        command,
        chat_id,
        cwd,
        kiro_args,
    )

    message = getattr(update, "effective_message", None) if update else None
    try:
        result = await run_kiro(kiro_args, cwd, config.command_timeout)
    except CommandTimeout as exc:
        logger.warning(
            "%s timed out after %d seconds in %s", command, exc.timeout, cwd
        )
        if message is not None:
            await message.reply_text(
                f"{command} timed out after {exc.timeout} seconds."
            )
        return
    except Exception as exc:  # noqa: BLE001 - relay any failure to the user
        logger.exception("%s failed in %s", command, cwd)
        if message is not None:
            await message.reply_text(f"{command} failed: {exc}")
        return

    await send_output(update, result, config.output_chunk_size)


@require_authorized
async def whoami_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/whoami``: report the logged-in Kiro identity.

    Invokes Kiro_CLI with ``["whoami"]`` and relays the captured output.

    Requirements: 5.1, 5.2
    """
    await _run_readonly_command(update, "/whoami", ["whoami"])


@require_authorized
async def sessions_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/sessions``: list saved Kiro chat sessions.

    Invokes Kiro_CLI with ``["chat", "--list-sessions"]`` and relays output.

    Requirements: 10.1
    """
    await _run_readonly_command(update, "/sessions", ["chat", "--list-sessions"])


@require_authorized
async def delete_session_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/delete_session <id>``: delete a saved Kiro session.

    The session id is read from ``context.args``. When no id is supplied the
    handler replies with the usage format and does NOT invoke Kiro_CLI
    (Requirement 10.3). Otherwise it invokes Kiro_CLI with
    ``["chat", "--delete-session", id]`` and relays the captured output. The id
    is passed as a discrete argument element so it can never be reinterpreted as
    a flag or shell token.

    Requirements: 10.2, 10.3
    """
    args = getattr(context, "args", None) or []
    session_id = args[0].strip() if args and args[0].strip() else ""
    if not session_id:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text("Format: /delete_session <session_id>")
        return

    config = get_config()
    if config.confirm_high_risk:
        chat_id = get_chat_id(update)
        if chat_id is None:
            return
        pending = create_pending_confirmation(
            chat_id,
            "delete_session",
            (session_id,),
            ttl_seconds=config.confirm_ttl_seconds,
        )
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text(
                f"\u26a0\ufe0f Confirm deletion of saved session {session_id!r}?\n"
                f"This confirmation expires in {config.confirm_ttl_seconds}s.",
                reply_markup=build_confirmation_keyboard(pending.token),
            )
        return

    await _run_readonly_command(
        update, "/delete_session", ["chat", "--delete-session", session_id]
    )


@require_authorized
async def models_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/models``: list available Kiro models.

    Invokes Kiro_CLI with ``["chat", "--list-models", "--format", "json"]`` and
    relays the captured output.

    Requirements: 11.1
    """
    await _run_readonly_command(
        update, "/models", ["chat", "--list-models", "--format", "json"]
    )


@require_authorized
async def settings_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/settings``: list Kiro settings.

    Invokes Kiro_CLI with ``["settings", "list", "--format", "json-pretty"]``
    and relays the captured output.

    Requirements: 11.2
    """
    await _run_readonly_command(
        update, "/settings", ["settings", "list", "--format", "json-pretty"]
    )


@require_authorized
async def agents_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/agents``: list available Kiro agents.

    Invokes Kiro_CLI with ``["agent", "list"]`` and relays the captured output.

    Requirements: 11.3
    """
    await _run_readonly_command(update, "/agents", ["agent", "list"])


@require_authorized
async def translate_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/translate <instruction>``: convert NL instruction via Kiro.

    The instruction is the free-text remainder read from ``context.args`` and
    joined with single spaces. When the instruction is empty after trimming the
    handler replies with the usage format and does NOT invoke Kiro_CLI
    (Requirement 12.2). Otherwise it invokes Kiro_CLI with
    ``["translate", instruction]`` (the instruction passed as a single discrete
    element) and relays the captured output.

    Requirements: 12.1, 12.2
    """
    args = getattr(context, "args", None) or []
    instruction = " ".join(args).strip()
    if not instruction:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text("Format: /translate <instruction>")
        return
    await _run_readonly_command(update, "/translate", ["translate", instruction])


@require_authorized
async def doctor_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/doctor``: surface Kiro health information.

    Invokes Kiro_CLI with ``["doctor", "--all"]`` and relays the captured
    output.

    Requirements: 13.1
    """
    await _run_readonly_command(update, "/doctor", ["doctor", "--all"])


@require_authorized
async def diagnostic_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/diagnostic``: surface Kiro diagnostic information.

    Invokes Kiro_CLI with ``["diagnostic", "--force"]`` and relays the captured
    output.

    Requirements: 13.2
    """
    await _run_readonly_command(update, "/diagnostic", ["diagnostic", "--force"])


# ---------------------------------------------------------------------------
# Execution command handlers
# ---------------------------------------------------------------------------
#
# These handlers cover the execution Kiro_CLI commands that accept a free-text
# prompt: ``/run``, ``/runtrusted``, ``/runtools``, and ``/resume``. Unlike the
# read-only commands, these are guarded by the per-user execution lock: at most
# one execution Task may run per chat at a time (Requirement 15.4). Each handler
# is decorated with ``@require_authorized`` so only whitelisted chats reach the
# body, and follows the same shape:
#
#   1. read the raw argument text and validate it (usage reply on bad input,
#      WITHOUT invoking Kiro_CLI),
#   2. reject the request if a Task is already running for the sender, directing
#      them to ``/queue`` or ``/cancel``,
#   3. build the Kiro argument list (everything after ``kiro_bin``) with each
#      user value as a discrete element, then
#   4. run the invocation as a tracked ``asyncio.Task`` recorded on
#      ``state.current_task`` and relay the result with :func:`send_output`.
#
# Raw argument text is reconstructed by joining ``context.args`` (which the
# Telegram framework whitespace-splits) with single spaces. This single,
# consistent approach is used for both plain-prompt commands and the
# pipe-separated commands (parsed further with :func:`parse_pipe_args`), so a
# prompt's internal spacing is preserved.
#
# Requirements: 6.1-6.6, 7.1-7.5, 8.1-8.6, 9.1-9.4, 15.4, 16.2, 18.3, 19.1, 20.2

# Message directing a user to ``/queue`` or ``/cancel`` when an execution Task
# is already running for them (Requirements 6.3, 7.4, 8.3, 9.3).
_BUSY_NOTICE = (
    "A task is already running for you. "
    "Use /queue to check its status or /cancel to stop it."
)


def _raw_arg_text(context: "ContextTypes.DEFAULT_TYPE") -> str:
    """Reconstruct the raw argument string from ``context.args``.

    ``context.args`` is the whitespace-split argument list the Telegram
    framework provides after the command word. Joining the parts with single
    spaces yields a stable raw string used for prompt and pipe parsing across
    all execution handlers, so a prompt keeps its internal spacing.
    """
    args = getattr(context, "args", None) or []
    return " ".join(args)


async def _run_execution_command(
    update: "Update",
    command: str,
    kiro_args: list[str],
    *,
    pre_notice: Optional[str] = None,
) -> None:
    """Run a tracked execution Kiro invocation under the per-user lock.

    Enforces the per-chat concurrency guard (Requirement 15.4): if a Task is
    already running for the sender the request is rejected, no Kiro invocation
    is started, and the user is directed to ``/queue`` or ``/cancel``
    (Requirements 6.3, 7.4, 8.3, 9.3). Otherwise the invocation runs as an
    ``asyncio.Task`` recorded on ``state.current_task`` so ``/queue`` and
    ``/cancel`` can observe and cancel it; the task reference is cleared in a
    ``finally`` block so the lock is always released.

    When ``pre_notice`` is provided it is sent before the task starts (used by
    ``/runtrusted`` to warn that full tool trust is in effect; Requirement 7.2).

    The Active_Project working directory always originates from the whitelist
    via :func:`get_project_dir` (Requirement 18.3), and the invocation (with its
    working directory) is logged (Requirement 19.1). A :class:`CommandTimeout`
    produces a timeout notice including the duration (Requirements 6.6, 8.6,
    16.2); a cancellation (via ``/cancel``) is swallowed here so the ``/cancel``
    handler can confirm it; any other exception produces a descriptive error
    reply (Requirement 20.2). No failure is re-raised, so a single failed
    command never crashes the Bot.
    """
    config = get_config()
    chat_id = get_chat_id(update)
    state = get_state(chat_id)
    message = getattr(update, "effective_message", None) if update else None

    # Concurrency guard: reject a second execution task for the same sender.
    if is_task_running(state):
        if message is not None:
            await message.reply_text(_BUSY_NOTICE)
        return

    # Per-chat rate limit check before spawning a subprocess.
    remaining = check_rate_limit(state, config.rate_limit_seconds)
    if remaining > 0:
        logger.warning(
            "Rate limit hit for %s (chat %s): %.1fs remaining",
            command,
            chat_id,
            remaining,
        )
        if message is not None:
            await message.reply_text(
                f"Rate limit active. Please wait {remaining:.1f}s before running another command."
            )
        return
    record_rate_limit(state)

    # Optional pre-run notice (e.g. the /runtrusted full-trust warning) is sent
    # before the result is produced (Requirement 7.2).
    if pre_notice is not None and message is not None:
        await message.reply_text(pre_notice)

    cwd = get_project_dir(state)
    logger.info(
        "Invoking Kiro for %s (chat %s) in project directory %s: %s",
        command,
        chat_id,
        cwd,
        kiro_args,
    )

    # Record the invocation as a tracked task so the concurrency guard, /queue,
    # and /cancel can observe it. The reference is cleared in the finally block.
    task = asyncio.ensure_future(
        run_kiro(kiro_args, cwd, config.command_timeout)
    )
    state.current_task = task
    try:
        result = await task
    except CommandTimeout as exc:
        logger.warning(
            "%s timed out after %d seconds in %s", command, exc.timeout, cwd
        )
        if message is not None:
            await message.reply_text(
                f"{command} timed out after {exc.timeout} seconds."
            )
        return
    except asyncio.CancelledError:
        # The task was cancelled via /cancel; that handler sends the
        # cancellation confirmation, so do not report an error here.
        logger.info("%s was cancelled in %s", command, cwd)
        return
    except Exception as exc:  # noqa: BLE001 - relay any failure to the user
        logger.exception("%s failed in %s", command, cwd)
        if message is not None:
            await message.reply_text(f"{command} failed: {exc}")
        return
    finally:
        state.current_task = None

    await send_output(update, result, config.output_chunk_size)


@require_authorized
async def run_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/run <prompt>``: safe non-interactive Kiro chat.

    The prompt is the raw argument text. When it is empty or whitespace-only the
    handler replies with the usage format and does NOT invoke Kiro_CLI
    (Requirement 6.2). When a Task is already running for the sender the request
    is rejected without invoking Kiro_CLI (Requirement 6.3). Otherwise it runs
    ``chat --no-interactive --wrap never <prompt>`` as a tracked task and relays
    the result with the exit code (Requirements 6.1, 6.4, 6.5); a timeout yields
    a notice with the duration (Requirement 6.6).
    """
    prompt = _raw_arg_text(context).strip()
    if not prompt:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text("Format: /run <prompt>")
        return
    await _run_execution_command(update, "/run", build_run_args(prompt))


@require_authorized
async def runtrusted_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/runtrusted <prompt>``: full-trust non-interactive Kiro chat.

    The prompt is the raw argument text. When it is empty or whitespace-only the
    handler replies with the usage format and does NOT invoke Kiro_CLI
    (Requirement 7.3). When a Task is already running for the sender the request
    is rejected (Requirement 7.4). Otherwise it sends a full-tool-trust warning
    before the result (Requirement 7.2) and runs
    ``chat --no-interactive --trust-all-tools --wrap never <prompt>`` as a
    tracked task, relaying the captured output (Requirements 7.1, 7.5).
    """
    prompt = _raw_arg_text(context).strip()
    if not prompt:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text("Format: /runtrusted <prompt>")
        return

    config = get_config()
    chat_id = get_chat_id(update)
    if config.confirm_high_risk:
        if chat_id is None:
            return
        state = get_state(chat_id)
        if is_task_running(state):
            message = getattr(update, "effective_message", None) if update else None
            if message is not None:
                await message.reply_text(_BUSY_NOTICE)
            return
        pending = create_pending_confirmation(
            chat_id,
            "runtrusted",
            (prompt,),
            ttl_seconds=config.confirm_ttl_seconds,
        )
        preview = prompt if len(prompt) <= 180 else f"{prompt[:177]}..."
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text(
                "\u26a0\ufe0f Confirm /runtrusted (FULL tool trust: --trust-all-tools)?\n"
                f"Prompt: {preview}\n"
                f"This confirmation expires in {config.confirm_ttl_seconds}s.",
                reply_markup=build_confirmation_keyboard(pending.token),
            )
        return

    await _run_execution_command(
        update,
        "/runtrusted",
        build_trusted_args(prompt),
        pre_notice=(
            "\u26a0\ufe0f Running with FULL tool trust (--trust-all-tools). "
            "Kiro may use any tool without further confirmation."
        ),
    )


@require_authorized
async def runtools_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/runtools <tools> | <prompt>``: scoped-trust Kiro chat.

    The raw argument text is split on the first ``|`` with :func:`parse_pipe_args`
    into a comma-separated tools list and a prompt. When there is no ``|``
    separator, the tools list is empty, or the prompt is empty after trimming,
    the handler replies with the usage format and does NOT invoke Kiro_CLI
    (Requirement 8.2). When a Task is already running for the sender the request
    is rejected (Requirement 8.3). Otherwise it runs
    ``chat --no-interactive --trust-tools <tools> --wrap never <prompt>`` as a
    tracked task and relays the result with the exit code (Requirements 8.1,
    8.4, 8.5); a timeout yields a notice with the duration (Requirement 8.6).
    """
    tools, prompt = parse_pipe_args(_raw_arg_text(context))
    if not tools or not prompt:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text(
                "Format: /runtools <tool1,tool2> | <prompt>"
            )
        return
    await _run_execution_command(
        update, "/runtools", build_tools_args(tools, prompt)
    )


@require_authorized
async def resume_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/resume <session_id> | <prompt>``: continue a saved session.

    The raw argument text is split on the first ``|`` with :func:`parse_pipe_args`
    into a session id and a prompt. When the session id or the prompt is empty
    after trimming (including a missing ``|`` separator) the handler replies with
    the usage format and does NOT invoke Kiro_CLI (Requirement 9.2). When a Task
    is already running for the sender the request is rejected (Requirement 9.3).
    Otherwise it runs
    ``chat --no-interactive --resume-id <session_id> --wrap never <prompt>`` as a
    tracked task and relays the captured output (Requirements 9.1, 9.4).
    """
    session_id, prompt = parse_pipe_args(_raw_arg_text(context))
    if not session_id or not prompt:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text(
                "Format: /resume <session_id> | <prompt>"
            )
        return
    await _run_execution_command(
        update, "/resume", build_resume_args(session_id, prompt)
    )


# ---------------------------------------------------------------------------
# Status, project, and help command handlers
# ---------------------------------------------------------------------------
#
# These non-Kiro handlers report or change the Bot's own state rather than
# invoking Kiro_CLI: ``/start`` and ``/help`` (command list), ``/status``
# (operational context), ``/projects`` / ``/project`` / ``/setproject``
# (project whitelist management), and ``/queue`` / ``/cancel`` (task state).
# Each is decorated with ``@require_authorized`` so only whitelisted chats
# reach the body, and each replies directly to the sender's message.
#
# Requirements: 3.1, 3.2, 4.1, 4.2, 4.3, 14.1, 14.2, 14.3, 14.4, 14.5, 14.6,
# 15.1, 15.2, 15.3

# The help text mirrors the README command table so the in-Telegram listing and
# the documentation stay in sync. ``/start`` and ``/help`` share this reply
# (Requirements 3.1, 3.2).
_HELP_TEXT = (
    "Kiro Telegram Bot - available commands:\n"
    "\n"
    "/start, /help - List the available commands.\n"
    "/explain - Explain the bot-only commands and when to use them.\n"
    "/status - Show chat ID, active project, task state, Kiro binary, "
    "and timeout.\n"
    "/whoami - Show the Kiro account logged in on the VPS.\n"
    "/run <prompt> - Run a prompt in safe non-interactive mode.\n"
    "/runtrusted <prompt> - Run a prompt with full tool trust.\n"
    "/runtools <tool1,tool2> | <prompt> - Run a prompt trusting only the "
    "listed Kiro tools (e.g. fs_read,fs_write).\n"
    "/resume <session_id> | <prompt> - Continue a saved session.\n"
    "/sessions - List saved sessions.\n"
    "/delete_session <session_id> - Delete a saved session.\n"
    "/models - List available models.\n"
    "/settings - Show Kiro settings.\n"
    "/agents - List available agents.\n"
    "/translate <instruction> - Translate a natural-language instruction "
    "via Kiro.\n"
    "/doctor, /diagnostic - Surface Kiro health information.\n"
    "/projects, /project, /setproject <alias> - View and switch the active "
    "project.\n"
    "/queue, /cancel - Inspect or cancel the running task.\n"
    "/logs - Show the last LOG_LINES lines of logs/bot.log."
)

_EXPLAIN_TEXT = (
    "Bot command notes:\n"
    "\n"
    "/runtools <tool1,tool2> | <prompt>\n"
    "Runs Kiro with only the listed tools trusted, for example "
    "fs_read,fs_write.\n"
    "\n"
    "/queue\n"
    "Shows whether your chat currently has a running /run-style task.\n"
    "\n"
    "/logs\n"
    "Shows the latest bot log lines from logs/bot.log.\n"
    "\n"
    "/projects\n"
    "Lists all project aliases configured in the PROJECTS whitelist.\n"
    "\n"
    "/project\n"
    "Shows your currently selected project alias and path.\n"
    "\n"
    "/setproject <alias>\n"
    "Switches your active project to one of the aliases shown by /projects.\n"
    "\n"
    "These are Telegram bot commands, not Kiro CLI slash commands. Use /help "
    "for the full command list."
)


async def _reply(update: "Update", text: str) -> None:
    """Reply to the sender's message with ``text`` when a message is present.

    A small helper shared by the status/project/task handlers so each stays a
    thin declaration. No-ops when the update carries no message.
    """
    message = getattr(update, "effective_message", None) if update else None
    if message is not None:
        await message.reply_text(text)


@require_authorized
async def start_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/start``: reply with the list of available commands.

    Shares the same command listing as ``/help`` (Requirement 3.1).
    """
    await _reply(update, _HELP_TEXT)


@require_authorized
async def help_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/help``: reply with the list of available commands.

    Shares the same command listing as ``/start`` (Requirement 3.2).
    """
    await _reply(update, _HELP_TEXT)


@require_authorized
async def explain_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/explain``: explain bot-only commands without invoking Kiro."""
    await _reply(update, _EXPLAIN_TEXT)


@require_authorized
async def status_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/status``: report the current operational context.

    Replies with the sender Chat_ID, the Active_Project alias and path, the
    current Task state (running while a Task is in flight, idle otherwise), the
    Kiro_CLI binary name, and the Command_Timeout value (Requirements 4.1, 4.2,
    4.3).
    """
    config = get_config()
    chat_id = get_chat_id(update)
    state = get_state(chat_id)
    alias = state.project_alias
    path = get_project_dir(state)
    task_state = "running" if is_task_running(state) else "idle"

    text = (
        "Status:\n"
        f"Chat ID: {chat_id}\n"
        f"Active project: {alias}\n"
        f"Project path: {path}\n"
        f"Task state: {task_state}\n"
        f"Kiro binary: {config.kiro_bin}\n"
        f"Command timeout: {config.command_timeout}s"
    )
    await _reply(update, text)


@require_authorized
async def projects_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/projects``: list every Project alias and its path.

    Requirement 14.1.
    """
    projects = get_config().projects
    lines = ["Projects:"]
    for alias, path in projects.items():
        lines.append(f"{alias}: {path}")
    await _reply(update, "\n".join(lines))


@require_authorized
async def project_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/project``: report the sender's Active_Project alias and path.

    Requirement 14.2.
    """
    state = get_state(get_chat_id(update))
    alias = state.project_alias
    path = get_project_dir(state)
    await _reply(update, f"Active project: {alias}\nPath: {path}")


@require_authorized
async def setproject_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/setproject <alias>``: switch the sender's Active_Project.

    When no alias is supplied the handler replies with the usage format
    (Requirement 14.4). Otherwise it delegates the decision to
    :func:`set_project` and branches on the :class:`SetProjectResult`:

      * ``OK`` -- confirm the change (Requirement 14.3).
      * ``NOT_IN_WHITELIST`` -- reject and direct the user to ``/projects``
        (Requirement 14.5).
      * ``PATH_MISSING`` -- reject and report the missing path (Requirement
        14.6).
    """
    args = getattr(context, "args", None) or []
    alias = args[0].strip() if args and args[0].strip() else ""
    if not alias:
        await _reply(update, "Format: /setproject <alias>")
        return

    state = get_state(get_chat_id(update))
    result = set_project(state, alias)
    if result is SetProjectResult.OK:
        await _reply(
            update,
            f"Active project changed to {alias} ({get_project_dir(state)}).",
        )
    elif result is SetProjectResult.NOT_IN_WHITELIST:
        await _reply(
            update,
            f"Unknown project {alias!r}. Use /projects to see available "
            "projects.",
        )
    else:  # SetProjectResult.PATH_MISSING
        missing_path = get_config().projects[alias]
        await _reply(
            update,
            f"Project {alias!r} path does not exist on the VPS: "
            f"{missing_path}",
        )


@require_authorized
async def queue_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/queue``: report whether a Task is running for the sender.

    Requirement 15.1.
    """
    state = get_state(get_chat_id(update))
    if is_task_running(state):
        await _reply(
            update,
            "A task is currently running. Use /cancel to stop it.",
        )
    else:
        await _reply(update, "No task is currently running.")


@require_authorized
async def cancel_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/cancel``: cancel the sender's running Task if one exists.

    When a Task is running for the sender it is cancelled and the cancellation
    is confirmed (Requirement 15.2). When no Task is running the handler replies
    that no active Task exists (Requirement 15.3).
    """
    state = get_state(get_chat_id(update))
    if is_task_running(state):
        state.current_task.cancel()
        await _reply(update, "Task cancelled.")
    else:
        await _reply(update, "No active task to cancel.")


@require_authorized
async def logs_command(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle ``/logs``: reply with the tail of the Log_File.

    Reads the last ``Config.log_lines`` lines of ``logs/bot.log`` via
    :func:`read_log_tail` and relays them to the sender. The lines are returned
    in their original order (most recent at the bottom) and chunked with
    :func:`chunk_output` so a long tail is split across multiple Telegram
    replies within ``Config.output_chunk_size``; when more than one chunk is
    sent each is labeled with its position in the sequence (Requirement 19.3).
    When the Log_File does not exist or is empty the handler replies that no log
    content is available (Requirement 19.4).
    """
    config = get_config()
    log_file = DEFAULT_LOG_DIR / LOG_FILE_NAME
    lines = read_log_tail(log_file, config.log_lines)

    if not lines:
        await _reply(update, "No log content is available.")
        return

    message = getattr(update, "effective_message", None) if update else None
    if message is None:
        return

    chunks = chunk_output("\n".join(lines), config.output_chunk_size)
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        if total > 1:
            await message.reply_text(f"[logs {index}/{total}]\n{chunk}")
        else:
            await message.reply_text(chunk)


# ---------------------------------------------------------------------------
# Global error handler and application bootstrap
# ---------------------------------------------------------------------------
#
# ``error_handler`` is the global handler registered with
# ``app.add_error_handler``. It catches any exception that escapes a command
# handler, logs it with a full traceback through the module logger, and -- when
# an originating chat can be determined -- replies with a brief error notice so
# the user is not left waiting. It is written to *never* raise: every effectful
# step is wrapped so a failure inside the handler cannot crash the application
# and the bot keeps polling (Requirements 20.1, 20.3).
#
# It is defined at module level (and does not import ``telegram``) so the unit
# tests in Task 11.2 can import and call it directly, and so ``import bot``
# continues to work in environments where python-telegram-bot is not installed.

# COMMAND_HANDLERS maps each Telegram command name to the handler coroutine that
# services it. ``build_application`` iterates this mapping to register a
# ``CommandHandler`` per entry, so adding or renaming a command only requires a
# change here. Defined at module level (no telegram import) so it stays
# importable without the package present.
COMMAND_HANDLERS: "dict[str, Callable[..., Awaitable[None]]]" = {
    "start": start_command,
    "help": help_command,
    "explain": explain_command,
    "status": status_command,
    "whoami": whoami_command,
    "run": run_command,
    "runtrusted": runtrusted_command,
    "runtools": runtools_command,
    "resume": resume_command,
    "sessions": sessions_command,
    "delete_session": delete_session_command,
    "models": models_command,
    "settings": settings_command,
    "agents": agents_command,
    "translate": translate_command,
    "doctor": doctor_command,
    "diagnostic": diagnostic_command,
    "projects": projects_command,
    "project": project_command,
    "setproject": setproject_command,
    "queue": queue_command,
    "cancel": cancel_command,
    "logs": logs_command,
}

# Brief notice sent to the user when an unhandled exception is caught by the
# global handler (Requirement 20.1). Kept generic so internal details are not
# leaked to the chat; the full traceback goes to the Log_File instead.
ERROR_NOTICE = "An unexpected error occurred while processing your command."


async def error_handler(update: object, context: object) -> None:
    """Global error handler: log the exception and notify the user.

    Registered via ``app.add_error_handler``. It logs the exception that
    escaped a command handler with a full traceback through the module logger
    and, when an originating chat/message can be determined, replies with a
    brief error notice (Requirements 20.1, 20.2). Every step is defensive so
    this function never raises: a failure while logging or while sending the
    notice is swallowed so the application keeps polling and one failed command
    cannot crash the service (Requirement 20.3).

    ``update`` and ``context`` are typed as ``object`` so this handler can be
    imported and unit-tested without python-telegram-bot installed; at runtime
    they are the library's ``Update`` and ``CallbackContext`` instances.

    Requirements: 20.1, 20.2, 20.3
    """
    # 1) Log the exception with traceback. ``context.error`` carries the raised
    #    exception in python-telegram-bot; fall back gracefully if absent.
    try:
        error = getattr(context, "error", None)
        if error is not None:
            logger.error("Unhandled exception in handler: %s", error, exc_info=error)
        else:
            logger.error("Unhandled exception in handler (no error on context)")
    except Exception:  # pragma: no cover - logging must never crash the bot
        pass

    # 2) Best-effort reply to the user so they are not left waiting. Any failure
    #    here (no chat, network error, etc.) is swallowed so the handler never
    #    raises (Requirement 20.3).
    try:
        message = getattr(update, "effective_message", None) if update else None
        if message is not None:
            await message.reply_text(ERROR_NOTICE)
    except Exception:  # pragma: no cover - defensive; never crash on reply
        try:
            logger.exception("Failed to send error notice to the user")
        except Exception:
            pass


async def confirm_callback_handler(
    update: "Update", context: "ContextTypes.DEFAULT_TYPE"
) -> None:
    """Handle inline confirmation callbacks for /runtrusted and /delete_session."""
    query = getattr(update, "callback_query", None) if update else None
    if query is None:
        return

    chat_id = get_chat_id(update)
    if chat_id is None:
        query_msg = getattr(query, "message", None)
        msg_chat = getattr(query_msg, "chat", None)
        raw_id = getattr(msg_chat, "id", None)
        if raw_id is not None:
            try:
                chat_id = int(raw_id)
            except (TypeError, ValueError):
                chat_id = None

    config = get_config()
    if not is_authorized(chat_id, config.allowed_chat_ids):
        logger.warning("Unauthorized callback attempt from chat ID %s", chat_id)
        try:
            await query.answer("Unauthorized.", show_alert=True)
        except Exception:  # pragma: no cover
            pass
        return

    data = getattr(query, "data", "") or ""
    if ":" not in data:
        await query.answer("Invalid confirmation payload.", show_alert=True)
        return
    op, token = data.split(":", 1)
    if op not in {"confirm", "cancel"} or not token:
        await query.answer("Invalid confirmation action.", show_alert=True)
        return

    pending = _pending_confirmations.get(token)
    if pending is None:
        await query.answer(
            "Confirmation expired or already processed.", show_alert=True
        )
        try:
            await query.edit_message_text("Confirmation expired or already processed.")
        except Exception:  # pragma: no cover
            pass
        return

    if pending.chat_id != chat_id:
        logger.warning(
            "Callback chat ID mismatch for token %s: expected %s, got %s",
            token,
            pending.chat_id,
            chat_id,
        )
        await query.answer(
            "This confirmation belongs to a different chat.", show_alert=True
        )
        return

    _pending_confirmations.pop(token, None)
    if time.monotonic() > pending.expires_at:
        await query.answer("Confirmation expired.", show_alert=True)
        try:
            await query.edit_message_text(
                "Confirmation expired. Please run the command again."
            )
        except Exception:  # pragma: no cover
            pass
        return

    if op == "cancel":
        await query.answer("Cancelled.")
        try:
            await query.edit_message_text(f"Cancelled /{pending.action}.")
        except Exception:  # pragma: no cover
            pass
        return

    await query.answer("Confirmed.")
    try:
        await query.edit_message_text(f"Confirmed /{pending.action}. Executing...")
    except Exception:  # pragma: no cover
        pass

    # Ensure effective_update carries effective_message and effective_chat for downstream helpers.
    effective_message = getattr(update, "effective_message", None) or getattr(
        query, "message", None
    )
    effective_chat = getattr(update, "effective_chat", None)
    if effective_chat is None:
        from types import SimpleNamespace

        effective_chat = SimpleNamespace(id=chat_id)
    if (
        getattr(update, "effective_message", None) is None
        or getattr(update, "effective_chat", None) is None
    ):
        from types import SimpleNamespace

        effective_update = SimpleNamespace(
            effective_chat=effective_chat,
            effective_message=effective_message,
            callback_query=query,
        )
    else:
        effective_update = update

    if pending.action == "runtrusted":
        prompt = pending.args[0]
        await _run_execution_command(
            effective_update,
            "/runtrusted",
            build_trusted_args(prompt),
            pre_notice=(
                "\u26a0\ufe0f Running with FULL tool trust (--trust-all-tools). "
                "Kiro may use any tool without further confirmation."
            ),
        )
    elif pending.action == "delete_session":
        session_id = pending.args[0]
        await _run_readonly_command(
            effective_update, "/delete_session", ["chat", "--delete-session", session_id]
        )


def build_application(config: Config):
    """Build the python-telegram-bot ``Application`` wired with all handlers.

    Uses the python-telegram-bot 21.x API: ``ApplicationBuilder().token(...)
    .build()``, a ``CommandHandler`` registered for every entry in
    :data:`COMMAND_HANDLERS`, a ``CallbackQueryHandler`` for 2-step confirmation
    callbacks, and the global :func:`error_handler` installed via
    ``add_error_handler``. ``telegram.ext`` is imported here (not at module
    level) so that ``import bot`` continues to work for the pure-logic tests in
    environments where python-telegram-bot is not installed.

    Returns the constructed ``Application``; the caller is responsible for
    running it (see :func:`main`).

    Requirements: 20.1, 20.2, 20.3
    """
    from telegram.ext import (
        ApplicationBuilder,
        CallbackQueryHandler,
        CommandHandler,
    )

    application = ApplicationBuilder().token(config.bot_token).build()

    for command, handler in COMMAND_HANDLERS.items():
        application.add_handler(CommandHandler(command, handler))

    application.add_handler(
        CallbackQueryHandler(confirm_callback_handler, pattern=r"^(?:confirm|cancel):")
    )

    # Install the global error handler last so any exception escaping a command
    # handler is caught and the bot keeps polling (Requirements 20.1, 20.3).
    application.add_error_handler(error_handler)

    return application


def main() -> None:
    """Entry point: load configuration (fail-fast) then build and run the bot.

    Configuration is loaded and validated first; a :class:`ConfigError` aborts
    startup with a clear message *before* any Telegram handler is installed
    (Requirement 20.3). After config validation the active configuration is
    installed, file logging is attached, the application is built with all
    command handlers plus the global error handler, and polling is started.
    """
    try:
        config = load_config_from_env()
    except ConfigError as exc:
        # Fail fast: report the offending value and abort startup.
        print(f"Configuration error: {exc}", file=sys.stderr)
        logger.error("Configuration error: %s", exc)
        sys.exit(1)

    # Make the validated configuration available to the authorization layer
    # (and later layers) via the module-level reference.
    set_config(config)

    # Attach the file handler to logs/bot.log so invocations, unauthorized
    # attempts, and errors are captured in the Log_File (Requirements 19.1,
    # 19.2). Done after config validation so a misconfiguration still aborts
    # before any handler installation.
    setup_logging()

    logger.info(
        "Configuration loaded: %d authorized chat(s), %d project(s), default %r",
        len(config.allowed_chat_ids),
        len(config.projects),
        config.default_project,
    )

    # Build the Telegram application (handlers + global error handler) and run
    # it. The telegram import lives inside build_application so importing this
    # module for the pure-logic tests does not require the package.
    application = build_application(config)
    logger.info("Starting Telegram polling with %d command handler(s)", len(COMMAND_HANDLERS))
    application.run_polling()


if __name__ == "__main__":
    main()
