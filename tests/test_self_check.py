"""Inspect's own sandbox conformance checks, against a local stand-in for Capsulate (no key, no network).

The stand-in runs every command on this machine as the user running the tests, so the checks exercise this package's
code: the job runner, exit codes and output, timeouts, stdin, users, the files calls and their errors. The same checks
run live against Capsulate in tests/test_live.py.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from inspect_ai.util._sandbox.self_check import *  # noqa: F403

from inspect_capsulate import CapsulateSandboxConfig, CapsulateSandboxEnvironment

# They add and remove accounts with adduser and userdel, which here would change the machine running the tests.
ADDS_ACCOUNTS = {"test_exec_as_user", "test_read_file_as_user", "test_write_file_as_user"}
# Commands run as root, as on a headless capsule, and root reads and writes files whatever their mode.
ROOT_IGNORES_MODES = {
    "test_read_file_not_allowed",
    "test_write_text_file_without_permissions",
    "test_write_binary_file_without_permissions",
}


@pytest.fixture
async def sandbox_env(api: object, tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[CapsulateSandboxEnvironment]:
    name = request.node.originalname
    if name in ADDS_ACCOUNTS:
        pytest.skip("adds accounts to the machine running the tests; runs live in tests/test_live.py")
    if name in ROOT_IGNORES_MODES:
        request.node.add_marker(pytest.mark.xfail(reason="commands run as root, which ignores file modes", strict=False))
    config = CapsulateSandboxConfig(working_dir=str(tmp_path / "workspace"))
    envs = await CapsulateSandboxEnvironment.sample_init("self-check", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment)
    try:
        yield env
    finally:
        await CapsulateSandboxEnvironment.sample_cleanup("self-check", config, envs, False)
