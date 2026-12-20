from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# tests/fake_api.py is imported by name.
sys.path.insert(0, str(Path(__file__).parent))

import fake_api  # noqa: E402

import inspect_capsulate._docker as docker_mod  # noqa: E402
import inspect_capsulate.sandbox as sandbox_mod  # noqa: E402

LIVE = os.environ.get("CAPSULATE_LIVE") == "1" and bool(os.environ.get("CAPSULATE_API_KEY"))
skip_unless_live = pytest.mark.skipif(
    not LIVE, reason="live test: set CAPSULATE_LIVE=1 and CAPSULATE_API_KEY (it launches capsules and spends a few credits)"
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """The record of launched capsules goes to a temporary folder; outside the live tests there is no real key."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(sandbox_mod, "_clients", {})
    monkeypatch.setattr(sandbox_mod, "_live", {})
    monkeypatch.setattr(sandbox_mod, "_prebuilt", {})
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.delenv("CAPSULATE_API_KEY", raising=False)
    monkeypatch.delenv("CAPSULATE_BASE_URL", raising=False)
    monkeypatch.setattr(docker_mod, "COMPOSE_ROOT", str(tmp_path / "compose"))


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[fake_api.FakeApi]:
    """A stand-in Capsulate API; every client the sandbox builds talks to it."""
    fake = fake_api.FakeApi()

    def client(api_key: str, base_url: str | None = None) -> Any:
        assert api_key == fake_api.KEY
        return fake.client()

    monkeypatch.setattr(sandbox_mod, "Capsulate", client)
    monkeypatch.setenv("CAPSULATE_API_KEY", fake_api.KEY)
    yield fake


def docker_works() -> bool:
    """Whether this machine runs Docker (the stand-in capsule is this machine, so its Docker is the capsule's)."""
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def compose_down(project: str) -> None:
    """Remove a compose project's containers from this machine (a real capsule takes them along when destroyed)."""
    argv = ["docker", "compose", "--project-name", project, "down", "--volumes", "--timeout", "1"]
    subprocess.run(argv, capture_output=True, timeout=120)
