"""Property-based test for the subprocess child environment (Task 4.2).

This test uses ``hypothesis`` with ``max_examples=100`` and covers design
Correctness Property 14 for ``build_child_env`` in ``bot.py``. The function is
pure (it neither reads the ambient process environment nor mutates its input),
so no external effects need to be mocked.
"""

from __future__ import annotations

import copy

from hypothesis import given, settings
from hypothesis import strategies as st

from bot import build_child_env

# The terminal-output variables forced by ``build_child_env``. Property 14
# requires them to be present with these values in the returned environment.
FORCED_VARS = {
    "NO_COLOR": "1",
    "KIRO_LOG_NO_COLOR": "1",
    "TERM": "dumb",
    "CLICOLOR": "0",
    "CLICOLOR_FORCE": "0",
}

# Environment-variable names and values: arbitrary text. We explicitly include
# the two forced names so Hypothesis exercises the case where the base mapping
# already carries (possibly different) values for them and they must be
# overridden to "1".
env_names = st.one_of(
    st.sampled_from(sorted(FORCED_VARS)),
    st.text(max_size=20),
)
base_env = st.dictionaries(keys=env_names, values=st.text(max_size=40), max_size=15)


# Property 14 ---------------------------------------------------------------
# Feature: kiro-telegram-bot, Property 14: For any base environment mapping,
# build_child_env returns an environment that disables terminal color/control
# output while preserving the other base entries.
# Validates: Requirements 18.4
@settings(max_examples=100)
@given(base=base_env)
def test_property_14_child_env_disables_color(base):
    # Snapshot the input so we can prove ``build_child_env`` never mutates it.
    base_before = copy.deepcopy(base)

    env = build_child_env(base)

    # The forced variables are always set to their plain-output values,
    # regardless of whatever value (if any) the base mapping carried for them.
    for key, value in FORCED_VARS.items():
        assert env[key] == value

    # Every other base entry is preserved verbatim. Entries whose name is one
    # of the forced variables are intentionally overridden, so they are
    # excluded from this preservation check.
    for key, value in base.items():
        if key in FORCED_VARS:
            continue
        assert env[key] == value

    # No extra keys are introduced beyond the base keys plus the forced vars.
    assert set(env) == set(base) | set(FORCED_VARS)

    # The base mapping is not mutated by the call.
    assert base == base_before
