"""Property-based tests for project resolution and the concurrency guard (Task 6.2).

These tests use ``hypothesis`` with ``max_examples=100`` and cover design
Correctness Properties 11, 12, and 13 for the task-manager / project-resolution
component in ``bot.py``:

  * Property 11 -- the concurrency-guard predicate ``is_task_running``.
  * Property 12 -- ``set_project`` accepts only whitelisted aliases whose path
    exists (filesystem existence is mocked so it is controllable).
  * Property 13 -- ``get_project_dir`` always returns a path that originates
    from the projects whitelist.

External effects (filesystem existence, the event loop) are mocked / driven so
the 100+ iterations stay cheap and deterministic.
"""

from __future__ import annotations

import asyncio
import string
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from bot import (
    Config,
    SetProjectResult,
    UserState,
    get_project_dir,
    is_task_running,
    is_whitelisted_alias,
    set_config,
    set_project,
)

# Reusable strategies -------------------------------------------------------

# Aliases are restricted to characters that survive trimming unchanged and do
# not collide with separators used elsewhere in the configuration.
ALIAS_ALPHABET = string.ascii_letters + string.digits + "_-"
alias_strategy = st.text(alphabet=ALIAS_ALPHABET, min_size=1, max_size=10)


def _make_config(projects: dict[str, Path], default_project: str) -> Config:
    """Build a valid :class:`Config` for installation via ``set_config``."""
    return Config(
        bot_token="test-token",
        allowed_chat_ids={123},
        projects=projects,
        default_project=default_project,
        kiro_bin="kiro-cli",
        command_timeout=300,
        output_chunk_size=3500,
        log_lines=80,
    )


def _projects_from_aliases(aliases) -> dict[str, Path]:
    """Map each alias to a distinct absolute, whitelisted path."""
    return {
        alias: Path(f"/srv/projects/{i}_{alias}").resolve()
        for i, alias in enumerate(sorted(aliases))
    }


# ---------------------------------------------------------------------------
# Property 11
# ---------------------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 11: For any user state in which a current
# task exists and is not done, every execution command is rejected, no new Kiro
# invocation is started, and the user is directed to /queue or /cancel.
# Validates: Requirements 6.3, 7.4, 8.3, 9.3, 15.4
@settings(max_examples=100, deadline=None)
@given(st.booleans())
def test_property_11_concurrency_guard(task_done):
    """``is_task_running`` is True exactly when a current task exists and is
    not done; it is False when there is no task or the task is done."""

    class FakeTask:
        """A minimal task-like object exposing ``done()`` for the guard."""

        def __init__(self, done: bool) -> None:
            self._done = done

        def done(self) -> bool:
            return self._done

    # A pending (not-done) task means a second execution must be blocked.
    pending_state = UserState(project_alias="main", current_task=FakeTask(done=False))
    assert is_task_running(pending_state) is True

    # A task whose done() reflects the drawn flag.
    state = UserState(project_alias="main", current_task=FakeTask(done=task_done))
    assert is_task_running(state) is (not task_done)

    # No current task -> never running.
    assert is_task_running(UserState(project_alias="main", current_task=None)) is False


def test_property_11_concurrency_guard_real_asyncio_task():
    """Cross-check the guard against a real ``asyncio.Task``: True while the
    task is pending, False once it has completed."""

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def worker() -> None:
            started.set()
            await release.wait()

        task = asyncio.ensure_future(worker())
        state = UserState(project_alias="main", current_task=task)

        # Let the worker start but keep it pending.
        await started.wait()
        assert is_task_running(state) is True

        # Release and await completion; the guard now reports not running.
        release.set()
        await task
        assert is_task_running(state) is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Property 12
# ---------------------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 12: For any projects whitelist and any
# requested alias, /setproject updates the sender's active project only when the
# alias exists in the whitelist (and its path exists); when the alias is not in
# the whitelist the active project is never changed to it and the request is
# rejected.
# Validates: Requirements 14.3, 14.5
@settings(max_examples=100, deadline=None)
@given(
    st.sets(alias_strategy, min_size=1, max_size=8),
    st.data(),
)
def test_property_12_set_project_only_whitelisted(aliases, data):
    projects = _projects_from_aliases(aliases)
    whitelist_aliases = sorted(projects.keys())
    default_alias = whitelist_aliases[0]
    set_config(_make_config(projects, default_alias))

    # The requested alias is either a real whitelisted alias or some other
    # (possibly non-whitelisted) string.
    requested = data.draw(
        st.one_of(
            st.sampled_from(whitelist_aliases),
            st.text(alphabet=ALIAS_ALPHABET, min_size=0, max_size=12),
        )
    )
    # Whether the alias's path "exists" on disk is controllable per example.
    path_exists = data.draw(st.booleans())

    in_whitelist = requested in projects

    # The pure membership predicate matches plain dict membership.
    assert is_whitelisted_alias(requested, projects) is in_whitelist

    state = UserState(project_alias=default_alias)

    with patch.object(Path, "exists", lambda self: path_exists):
        result = set_project(state, requested)

    if not in_whitelist:
        # Not whitelisted -> rejected and active project never changed to it.
        assert result is SetProjectResult.NOT_IN_WHITELIST
        assert result.ok is False
        assert state.project_alias == default_alias
        assert state.project_alias != requested or requested == default_alias
    elif not path_exists:
        # Whitelisted but path missing -> rejected, active project unchanged.
        assert result is SetProjectResult.PATH_MISSING
        assert result.ok is False
        assert state.project_alias == default_alias
    else:
        # Whitelisted and path exists -> active project updated.
        assert result is SetProjectResult.OK
        assert result.ok is True
        assert state.project_alias == requested


# ---------------------------------------------------------------------------
# Property 13
# ---------------------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 13: For any chat and any active-project
# alias (including an alias not present in the whitelist), the working directory
# resolved for a Kiro invocation is always one of the paths in the projects
# whitelist.
# Validates: Requirements 18.3
@settings(max_examples=100, deadline=None)
@given(
    st.sets(alias_strategy, min_size=1, max_size=8),
    st.data(),
)
def test_property_13_working_dir_from_whitelist(aliases, data):
    projects = _projects_from_aliases(aliases)
    whitelist_aliases = sorted(projects.keys())
    default_alias = data.draw(st.sampled_from(whitelist_aliases))
    set_config(_make_config(projects, default_alias))

    # The active alias may be a real whitelisted alias OR an alias not present
    # in the whitelist (simulating stale/invalid state).
    active_alias = data.draw(
        st.one_of(
            st.sampled_from(whitelist_aliases),
            st.text(alphabet=ALIAS_ALPHABET, min_size=0, max_size=12),
        )
    )
    state = UserState(project_alias=active_alias)

    resolved = get_project_dir(state)

    # The working directory always originates from the whitelist.
    assert resolved in set(projects.values())
    # When the active alias is itself whitelisted, the mapped path is used.
    if active_alias in projects:
        assert resolved == projects[active_alias]
