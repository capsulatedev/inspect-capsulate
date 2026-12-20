"""Inspect's own sandbox conformance checks on a real headless capsule (one per check). Accounts are added in the
capsule, so every check runs. Set CAPSULATE_LIVE=1 and CAPSULATE_API_KEY; CAPSULATE_LIVE_TEMPLATE picks the template."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from conftest import skip_unless_live
from inspect_ai.util._sandbox.self_check import *  # noqa: F403

from inspect_capsulate import CapsulateSandboxConfig, CapsulateSandboxEnvironment

pytestmark = [pytest.mark.live, skip_unless_live]

# Commands run as root on a headless capsule, and root reads and writes files whatever their mode.
ROOT_IGNORES_MODES = {
    "test_read_file_not_allowed",
    "test_write_text_file_without_permissions",
    "test_write_binary_file_without_permissions",
}

# Inspect's checks that switch users add an account with `adduser --comment`; adduser on Ubuntu 22.04 names that
# option --gecos. For those checks a capsule whose adduser lacks it gets a wrapper that renames the option.
ADDS_A_USER = {"test_exec_as_user", "test_read_file_as_user", "test_write_file_as_user"}
ADDUSER_COMMENT_SHIM = r"""
[ -e /usr/sbin/adduser.real ] && exit 0
adduser --help 2>&1 | grep -q -e --comment && exit 0
mv /usr/sbin/adduser /usr/sbin/adduser.real || exit 1
cat > /usr/sbin/adduser <<'SHIM'
#!/bin/sh
for a; do shift; [ "$a" = --comment ] && a=--gecos; set -- "$@" "$a"; done
exec /usr/sbin/adduser.real "$@"
SHIM
chmod 755 /usr/sbin/adduser
"""


@pytest.fixture
async def sandbox_env(request: pytest.FixtureRequest) -> AsyncIterator[CapsulateSandboxEnvironment]:
    if request.node.originalname in ROOT_IGNORES_MODES:
        request.node.add_marker(pytest.mark.xfail(reason="commands run as root, which ignores file modes", strict=False))
    config = CapsulateSandboxConfig(template=os.environ.get("CAPSULATE_LIVE_TEMPLATE") or "ubuntu-22.04-headless")
    envs = await CapsulateSandboxEnvironment.sample_init("live-self-check", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment)
    try:
        if request.node.originalname in ADDS_A_USER:
            res = await env.exec(["/bin/sh", "-c", ADDUSER_COMMENT_SHIM], user="root", timeout=60)
            assert res.success, res.stderr
        yield env
    finally:
        await CapsulateSandboxEnvironment.sample_cleanup("live-self-check", config, envs, False)
