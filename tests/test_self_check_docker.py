"""Inspect's own sandbox conformance checks through Docker: a Dockerfile task, built once per task and run in its
container with `docker exec`. The stand-in capsule is this machine, so its Docker builds and runs the container; the
checks skip when no Docker runs here. Accounts are added inside the container, so those checks run too."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from conftest import compose_down, docker_works
from inspect_ai.util._sandbox.self_check import *  # noqa: F403

from inspect_capsulate import CapsulateSandboxConfig, CapsulateSandboxEnvironment

pytestmark = pytest.mark.skipif(not docker_works(), reason="needs Docker on this machine")

DOCKERFILE = str(Path(__file__).parent / "docker" / "Dockerfile")
# The image's user is root, and root reads and writes files whatever their mode.
ROOT_IGNORES_MODES = {
    "test_read_file_not_allowed",
    "test_write_text_file_without_permissions",
    "test_write_binary_file_without_permissions",
}


@pytest.fixture
async def sandbox_env(api: object, request: pytest.FixtureRequest) -> AsyncIterator[CapsulateSandboxEnvironment]:
    if request.node.originalname in ROOT_IGNORES_MODES:
        request.node.add_marker(pytest.mark.xfail(reason="the image runs as root, which ignores file modes", strict=False))
    config = CapsulateSandboxConfig(compose=DOCKERFILE)
    await CapsulateSandboxEnvironment.task_init("self-check", config)
    envs = await CapsulateSandboxEnvironment.sample_init("self-check", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment) and env.project is not None
    try:
        yield env
    finally:
        await CapsulateSandboxEnvironment.sample_cleanup("self-check", config, envs, False)
        await CapsulateSandboxEnvironment.task_cleanup("self-check", config, True)
        compose_down(env.project.name)
