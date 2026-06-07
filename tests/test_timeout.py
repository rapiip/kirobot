"""Example-based timeout tests for the subprocess executor.

These are representative example cases (not property iteration). They drive the
async :func:`bot.run_process` via ``asyncio.run`` using a short-lived dummy
subprocess (the current Python interpreter) so the tests stay quick.

Requirements: 6.6, 8.6, 16.1, 16.2
"""

import asyncio
import sys
import time
from pathlib import Path

import pytest

import bot


def test_run_process_raises_command_timeout_with_duration():
    """A child that runs longer than the timeout raises ``CommandTimeout``.

    The raised exception exposes the configured duration via ``.timeout``.

    Requirements: 6.6, 8.6, 16.1, 16.2
    """
    timeout = 1
    args = [sys.executable, "-c", "import time; time.sleep(5)"]

    start = time.monotonic()
    with pytest.raises(bot.CommandTimeout) as exc_info:
        asyncio.run(run(args, timeout))
    elapsed = time.monotonic() - start

    # The configured duration is accessible on the exception.
    assert exc_info.value.timeout == timeout
    # The call returns promptly (child was killed/reaped, not left running for
    # its full 5-second sleep).
    assert elapsed < 4


def test_run_process_returns_zero_for_fast_command():
    """A fast command completes normally and returns exit code 0.

    Requirements: 16.1
    """
    args = [sys.executable, "-c", "print('hi')"]

    exit_code, stdout, _stderr = asyncio.run(run(args, timeout=10))

    assert exit_code == 0
    assert "hi" in stdout


def test_run_process_cancellation_kills_child(tmp_path):
    """Cancelling ``run_process`` kills the child instead of orphaning it."""
    marker = tmp_path / "child-completed.txt"
    script = (
        "import pathlib, sys, time; "
        "time.sleep(1); "
        "pathlib.Path(sys.argv[1]).write_text('done', encoding='utf-8')"
    )
    args = [sys.executable, "-c", script, str(marker)]

    async def scenario():
        task = asyncio.create_task(
            bot.run_process(args, cwd=tmp_path, timeout=10)
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(1.2)

    asyncio.run(scenario())

    assert not marker.exists()


async def run(args, timeout):
    return await bot.run_process(args, cwd=Path.cwd(), timeout=timeout)
