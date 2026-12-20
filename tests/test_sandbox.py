"""The sandbox's lifecycle and settings on the stand-in API: launch, cleanup, the record, limits and errors."""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import anyio
import fake_api
import pytest
from capsulate import CapsulateError
from inspect_ai.util import ComposeConfig, SandboxEnvironmentConfigType, SandboxUnavailableError

import inspect_capsulate.sandbox as sandbox_mod
from inspect_capsulate import CapsulateSandboxConfig, CapsulateSandboxEnvironment
from inspect_capsulate.sandbox import _record_path, _resolve


def launches(api: fake_api.FakeApi) -> list[dict[str, object]]:
    return [b for m, p, b in api.calls if m == "POST" and p == "/sessions"]


def record() -> dict[str, dict[str, object]]:
    return json.loads(_record_path().read_text())


async def start(config: SandboxEnvironmentConfigType | None, task: str = "t") -> CapsulateSandboxEnvironment:
    envs = await CapsulateSandboxEnvironment.sample_init(task, config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment)
    return env


async def test_sample_launches_a_capsule_and_cleanup_destroys_it(api: fake_api.FakeApi, tmp_path: Path) -> None:
    work = tmp_path / "work"
    config = CapsulateSandboxConfig(template="ubuntu-24.04-headless", size="2c4g", region="hel1", working_dir=str(work))
    envs = await CapsulateSandboxEnvironment.sample_init("t", config, {})
    assert list(envs) == ["default"]
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment)
    [body] = launches(api)
    assert body["templateId"] == "ubuntu-24.04-headless" and body["size"] == "2c4g" and body["region"] == "hel1"
    assert work.is_dir(), "the working directory is made in a new capsule"
    assert env.default_user == subprocess.check_output(["id", "-un"], text=True).strip()
    assert list(record()["capsules"]) == [env.capsule.id]

    await CapsulateSandboxEnvironment.sample_cleanup("t", config, envs, False)
    assert api.capsules[env.capsule.id]["status"] == "DESTROYED"
    assert record()["capsules"] == {}


async def test_settings_come_from_the_environment_when_unset(api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPSULATE_TEMPLATE", "debian-12-headless")
    monkeypatch.setenv("CAPSULATE_SIZE", "4c8g")
    monkeypatch.setenv("CAPSULATE_REGION", "fsn1")
    cfg, source = _resolve(None)
    assert (cfg.template, cfg.size, cfg.region, source) == ("debian-12-headless", "4c8g", "fsn1", None)
    monkeypatch.delenv("CAPSULATE_TEMPLATE")
    assert _resolve(None)[0].template == "ubuntu-22.04-headless"


def test_configs_it_takes(tmp_path: Path) -> None:
    assert _resolve(CapsulateSandboxConfig(compose="compose.yaml"))[1] == "compose.yaml"
    assert _resolve(str(tmp_path / "Dockerfile"))[1] == str(tmp_path / "Dockerfile")
    assert _resolve(str(tmp_path / "docker-compose.yml"))[1] == str(tmp_path / "docker-compose.yml")
    compose = ComposeConfig.model_validate({"services": {"default": {"image": "busybox"}}})
    assert _resolve(compose)[1] is compose
    with pytest.raises(ValueError, match="not a compose file or Dockerfile"):
        _resolve("settings.toml")
    restored = CapsulateSandboxEnvironment.config_deserialize(CapsulateSandboxConfig(size="2c4g").model_dump())
    assert restored == CapsulateSandboxConfig(size="2c4g")
    assert "compose.yaml" in CapsulateSandboxEnvironment.config_files()
    assert "Dockerfile" in CapsulateSandboxEnvironment.config_files()
    assert CapsulateSandboxEnvironment.is_docker_compatible()


async def test_no_key_is_a_clear_error() -> None:
    with pytest.raises(ValueError, match="set CAPSULATE_API_KEY"):
        await CapsulateSandboxEnvironment.sample_init("t", None, {})


async def test_a_refused_launch_says_why(api: fake_api.FakeApi) -> None:
    api.fail_next("POST", "/sessions", 403, {"error": "limit", "message": "concurrent capsule limit reached (1)"})
    with pytest.raises(RuntimeError, match="Lower --max-sandboxes"):
        await CapsulateSandboxEnvironment.sample_init("t", None, {})


async def test_default_concurrency_is_the_team_limit(api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    api.limits["maxConcurrent"] = 4
    assert CapsulateSandboxEnvironment.default_concurrency() == 4
    api.fail_next("GET", "/limits", 500)
    assert CapsulateSandboxEnvironment.default_concurrency() is None
    monkeypatch.delenv("CAPSULATE_API_KEY")
    assert CapsulateSandboxEnvironment.default_concurrency() is None


async def test_task_cleanup_removes_what_its_config_left(api: fake_api.FakeApi, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # Inspect calls task_cleanup once per config of a run, with the task name "shutdown".
    mine = CapsulateSandboxConfig(working_dir=str(tmp_path / "a"))
    other = CapsulateSandboxConfig(working_dir=str(tmp_path / "b"))
    left = await start(mine, "task-1")
    kept = await start(other, "task-1")

    await CapsulateSandboxEnvironment.task_cleanup("shutdown", mine, cleanup=False)
    assert api.capsules[left.capsule.id]["status"] == "ACTIVE"
    assert left.capsule.id in caplog.text and "inspect sandbox cleanup capsulate" in caplog.text

    await CapsulateSandboxEnvironment.task_cleanup("shutdown", mine, cleanup=True)
    assert api.capsules[left.capsule.id]["status"] == "DESTROYED"
    assert api.capsules[kept.capsule.id]["status"] == "ACTIVE"
    assert list(record()["capsules"]) == [kept.capsule.id]


async def test_cli_cleanup_removes_recorded_capsules_and_snapshots(
    api: fake_api.FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = CapsulateSandboxConfig(working_dir=str(tmp_path / "w"))
    a = await start(config)
    b = await start(config)
    snap = a.capsule.snapshot("left")
    sandbox_mod._record_update(lambda d: d["snapshots"].update({snap["id"]: {"capsule": a.capsule.id, "base_url": None}}))
    sandbox_mod._live.clear()  # as in a new process: only the record knows them

    await CapsulateSandboxEnvironment.cli_cleanup(b.capsule.id)
    assert api.capsules[b.capsule.id]["status"] == "DESTROYED"
    assert api.capsules[a.capsule.id]["status"] == "ACTIVE"

    await CapsulateSandboxEnvironment.cli_cleanup(None)
    assert api.capsules[a.capsule.id]["status"] == "DESTROYED"
    assert api.snapshots == {}
    assert record() == {"capsules": {}, "snapshots": {}}
    out = capsys.readouterr().out
    assert f"removed capsule {a.capsule.id}" in out and f"deleted snapshot {snap['id']}" in out


async def test_a_snapshot_delete_waits_while_its_capsules_go(
    api: fake_api.FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Right after the capsules started from a snapshot are destroyed, production answers its delete with 502.
    slept: list[float] = []
    monkeypatch.setattr(sandbox_mod, "_sleep", slept.append)
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    snap = env.capsule.snapshot("built")["id"]
    api.fail_next("DELETE", f"/snapshots/{snap}", 502, "Bad Gateway")
    api.fail_next("DELETE", f"/snapshots/{snap}", 409, {"error": "conflict", "message": "snapshot has clones"})
    sandbox_mod._delete_snapshot(api.client(), env.capsule.id, snap)
    assert api.snapshots == {}
    assert slept == [2.0, 4.0]


async def test_a_snapshot_delete_stops_asking_in_time_and_on_a_refusal(
    api: fake_api.FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_mod, "_sleep", lambda _: None)
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    snap = env.capsule.snapshot("built")["id"]
    api.fail_next("DELETE", f"/snapshots/{snap}", 403, {"error": "forbidden", "message": "not your snapshot"})
    with pytest.raises(CapsulateError) as refused:
        sandbox_mod._delete_snapshot(api.client(), env.capsule.id, snap)
    assert refused.value.status == 403
    monkeypatch.setattr(sandbox_mod, "SNAPSHOT_DELETE_WAIT_SEC", 0)
    api.fail_next("DELETE", f"/snapshots/{snap}", 502, "Bad Gateway")
    with pytest.raises(CapsulateError) as gave_up:
        sandbox_mod._delete_snapshot(api.client(), env.capsule.id, snap)
    assert gave_up.value.status == 502
    assert snap in api.snapshots


async def test_an_ended_capsule_makes_the_sandbox_unavailable(api: fake_api.FakeApi, tmp_path: Path) -> None:
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    api.expire(env.capsule.id)
    with pytest.raises(SandboxUnavailableError, match="has ended"):
        await env.exec(["true"])
    with pytest.raises(SandboxUnavailableError, match="has ended"):
        await env.read_file("x")


async def test_bad_variable_names_are_refused(api: fake_api.FakeApi, tmp_path: Path) -> None:
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    with pytest.raises(ValueError, match="invalid environment variable"):
        await env.exec(["true"], env={"A B": "1"})


async def test_a_cancelled_command_is_stopped_in_the_capsule(
    api: fake_api.FakeApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_mod, "CANCEL_POLL_SEC", 1)
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    marker = "cancel_" + uuid.uuid4().hex[:12]
    with anyio.move_on_after(2):
        await env.exec(["sh", "-c", f"echo {marker} >/dev/null && sleep 60; :"])
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        ps = await env.exec(["sh", "-c", f"ps ax -o args | grep {marker} | grep -v grep || true"])
        if not ps.stdout.strip():
            break
        await anyio.sleep(1)
    assert not ps.stdout.strip(), f"still running: {ps.stdout}"


async def test_large_output_and_files_go_through_the_files_api(api: fake_api.FakeApi, tmp_path: Path) -> None:
    env = await start(CapsulateSandboxConfig(working_dir=str(tmp_path / "w")))
    res = await env.exec(["sh", "-c", "head -c 3000000 /dev/zero | tr '\\0' x"])
    assert res.success and len(res.stdout) == 3_000_000
    data = os.urandom(40 << 20)
    await env.write_file("big.bin", data)
    assert await env.read_file("big.bin", text=False) == data
