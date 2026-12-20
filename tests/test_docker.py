"""Docker inside the capsule: compose projects, the default service, sample metadata, and images built once per task.

The stand-in capsule is this machine, so its Docker builds and runs the containers; these tests skip without one."""

from __future__ import annotations

import gzip
import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import fake_api
import pytest
from conftest import compose_down, docker_works
from evals import accuracy, run

from inspect_capsulate import CapsulateSandboxConfig, CapsulateSandboxEnvironment
from inspect_capsulate._docker import DockerError, Project, exec_argv, pack
from inspect_capsulate._shell import Result

HERE = Path(__file__).parent / "docker"
needs_docker = pytest.mark.skipif(not docker_works(), reason="needs Docker on this machine")


def launches(api: fake_api.FakeApi) -> list[dict[str, Any]]:
    return [b for m, p, b in api.calls if m == "POST" and p == "/sessions"]


def builds(api: fake_api.FakeApi) -> int:
    return sum(1 for cmd in api.execs() if "compose" in cmd and "build" in cmd)


@pytest.fixture
async def projects() -> AsyncIterator[list[str]]:
    """Compose projects to take down from this machine after the test."""
    names: list[str] = []
    yield names
    for name in names:
        compose_down(name)


# --- without Docker ----------------------------------------------------------------------------------------------------


def test_exec_argv() -> None:
    argv = exec_argv("c1", ["ls", "-l"], user="app", cwd="/w", env={"A": "1"}, stdin=True, timeout=30)
    assert argv == [
        "docker", "exec", "--interactive", "--user", "app", "--workdir", "/w", "--env", "A=1", "c1",
        "/usr/bin/timeout", "-k", "5s", "30s", "ls", "-l",
    ]  # fmt: skip
    assert exec_argv("c1", ["true"]) == ["docker", "exec", "c1", "true"]
    assert exec_argv("c1", ["true"], timeout=5, timeout_bin=None) == ["docker", "exec", "c1", "true"]
    with pytest.raises(ValueError, match="invalid environment variable"):
        exec_argv("c1", ["true"], env={"1A": "x"})


def test_pack_is_stable_and_leaves_git_out(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("print(1)\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    first = pack(tmp_path, {"extra.yaml": b"services: {}\n"})
    assert first == pack(tmp_path, {"extra.yaml": b"services: {}\n"})
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(first))) as tar:
        names = tar.getnames()
    assert names == ["app", "app/main.py", "extra.yaml"]


class _NoDocker:
    capsule = type("C", (), {"id": "sess-1"})()

    def run(self, argv: list[str], **_: Any) -> Result:
        return Result(stdout="", stderr="sh: 1: docker: not found", exit_code=127)


def test_a_capsule_without_docker_says_which_template_has_it() -> None:
    project = Project(_NoDocker(), "p1")  # type: ignore[arg-type]
    with pytest.raises(DockerError, match="ubuntu-22.04-headless"):
        project.wait_ready()


def test_project_names_and_variables_are_checked() -> None:
    with pytest.raises(ValueError, match="project name"):
        Project(_NoDocker(), "Bad Name")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="environment variable"):
        Project(_NoDocker(), "p1", env={"A-B": "x"})  # type: ignore[arg-type]


# --- with Docker -------------------------------------------------------------------------------------------------------


@needs_docker
async def test_compose_services_default_first_with_sample_metadata(api: fake_api.FakeApi, projects: list[str]) -> None:
    config = CapsulateSandboxConfig(compose=str(HERE / "compose.yaml"))
    await CapsulateSandboxEnvironment.task_init("t", config)
    assert launches(api) == [], "a compose file that reads sample metadata is built in each sample"

    envs = await CapsulateSandboxEnvironment.sample_init("t", config, {"label": "seven"})
    agent, helper = envs["agent"], envs["helper"]
    assert isinstance(agent, CapsulateSandboxEnvironment) and isinstance(helper, CapsulateSandboxEnvironment)
    assert agent.project is not None
    projects.append(agent.project.name)
    assert list(envs) == ["agent", "helper"], "the x-default service comes first"
    assert agent.capsule.id == helper.capsule.id, "every service runs in the sample's one capsule"

    res = await agent.exec(["sh", "-c", 'echo "$TASK_LABEL in $(pwd)"'])
    assert res.stdout == "seven in /work\n"
    assert (await helper.exec(["pwd"])).stdout == "/srv\n"
    await agent.write_file("notes/a.txt", "hello")
    assert await agent.read_file("/work/notes/a.txt") == "hello"
    with pytest.raises(FileNotFoundError):
        await helper.read_file("/work/notes/a.txt")

    await CapsulateSandboxEnvironment.sample_cleanup("t", config, envs, False)
    assert api.capsules[agent.capsule.id]["status"] == "DESTROYED"


@needs_docker
async def test_images_are_built_once_per_task_and_samples_start_from_the_snapshot(api: fake_api.FakeApi, projects: list[str]) -> None:
    config = CapsulateSandboxConfig(compose=str(HERE / "Dockerfile"))
    await CapsulateSandboxEnvironment.task_init("t", config)
    [snapshot] = api.snapshots
    [builder] = launches(api)
    assert "snapshotId" not in builder
    assert builds(api) == 1
    assert all(c["status"] == "DESTROYED" for c in api.capsules.values()), "the build capsule is removed"

    for _ in range(2):
        envs = await CapsulateSandboxEnvironment.sample_init("t", config, {})
        env = envs["default"]
        assert isinstance(env, CapsulateSandboxEnvironment) and env.project is not None
        projects.append(env.project.name)
        assert (await env.exec(["pwd"])).stdout == "/work\n"
        await CapsulateSandboxEnvironment.sample_cleanup("t", config, envs, False)
        compose_down(env.project.name)
    assert [b.get("snapshotId") for b in launches(api)[1:]] == [snapshot, snapshot]
    assert builds(api) == 1, "samples do not build"

    await CapsulateSandboxEnvironment.task_cleanup("t", config, True)
    assert api.snapshots == {}


@needs_docker
async def test_a_refused_snapshot_falls_back_to_a_build_in_each_sample(api: fake_api.FakeApi, projects: list[str]) -> None:
    config = CapsulateSandboxConfig(compose=str(HERE / "Dockerfile"))
    api.fail_next("POST", "/snapshot", 403, {"error": "plan", "message": "snapshots need a plan"})
    await CapsulateSandboxEnvironment.task_init("t", config)
    assert api.snapshots == {}
    envs = await CapsulateSandboxEnvironment.sample_init("t", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment) and env.project is not None
    projects.append(env.project.name)
    assert "snapshotId" not in launches(api)[-1]
    assert builds(api) == 2
    assert (await env.exec(["true"])).success


@needs_docker
async def test_prebuild_off_builds_in_each_sample(api: fake_api.FakeApi, projects: list[str]) -> None:
    config = CapsulateSandboxConfig(compose=str(HERE / "Dockerfile"), prebuild=False)
    await CapsulateSandboxEnvironment.task_init("t", config)
    assert launches(api) == []
    envs = await CapsulateSandboxEnvironment.sample_init("t", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment) and env.project is not None
    projects.append(env.project.name)
    assert builds(api) == 1


@needs_docker
async def test_a_compose_file_without_a_default_service_fails_and_removes_the_capsule(
    api: fake_api.FakeApi, tmp_path: Path, projects: list[str]
) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text('services:\n  one:\n    image: buildpack-deps:bookworm-scm\n    command: "tail -f /dev/null"\n    init: true\n')
    config = CapsulateSandboxConfig(compose=str(compose))
    from inspect_capsulate.sandbox import _docker_spec

    projects.append(_docker_spec(str(compose)).project)
    with pytest.raises(DockerError, match="No 'default' service"):
        await CapsulateSandboxEnvironment.sample_init("t", config, {})
    assert all(c["status"] == "DESTROYED" for c in api.capsules.values())


@needs_docker
@pytest.mark.parametrize("config", ["Dockerfile", "compose.yaml"])
async def test_an_eval_runs_to_a_score(api: fake_api.FakeApi, config: str, tmp_path: Path) -> None:
    """Inspect's own eval loop: task init (the build once), the sample, its score, and every cleanup."""
    log = await anyio.to_thread.run_sync(lambda: run(("capsulate", str(HERE / config)), f"eval-{config}", str(tmp_path / "logs")))
    assert accuracy(log) == 1.0
    assert all(c["status"] == "DESTROYED" for c in api.capsules.values())
    assert api.snapshots == {}
    for cap in api.capsules.values():
        compose_down(_project_of(api, cap["sessionId"]))


def _project_of(api: fake_api.FakeApi, session: str) -> str:
    for m, p, b in api.calls:
        if m == "POST" and p == f"/sessions/{session}/exec":
            for arg in b["cmd"]:
                if isinstance(arg, str) and arg.startswith("inspect-") and len(arg) == 20:
                    return arg
    return "none"


@needs_docker
async def test_a_sample_whose_snapshot_launch_fails_builds_itself(api: fake_api.FakeApi, projects: list[str]) -> None:
    config = CapsulateSandboxConfig(compose=str(HERE / "Dockerfile"))
    await CapsulateSandboxEnvironment.task_init("startup", config)
    api.fail_next("POST", "/sessions", 429, {"error": "free_node_full", "message": "The node that holds this capsule's data is full"})
    envs = await CapsulateSandboxEnvironment.sample_init("t", config, {})
    env = envs["default"]
    assert isinstance(env, CapsulateSandboxEnvironment) and env.project is not None
    projects.append(env.project.name)
    assert "snapshotId" not in launches(api)[-1]
    assert builds(api) == 2
    await CapsulateSandboxEnvironment.sample_cleanup("t", config, envs, False)
    await CapsulateSandboxEnvironment.task_cleanup("shutdown", config, True)
    assert api.snapshots == {}
