"""The `capsulate` sandbox environment for Inspect AI.

Each sample gets its own Capsulate capsule, a KVM virtual machine, launched in `sample_init` and destroyed in
`sample_cleanup`. Commands run as jobs inside the capsule through the shared runner in `_shell.py`: a command of any
length works, its timeout is enforced in the capsule and stops its whole process group, and output past 1 MiB,
large stdin and large files travel through the capsule's files API.

A Dockerfile or compose file (the task's own, as Inspect's `docker` sandbox takes it) runs with Docker inside the
capsule: the build context is uploaded, the images built, the services started, and commands and files go to the
default service with `docker exec`. By default the images are built once per task and the capsule saved as a
snapshot, so each sample's capsule starts from it with the images in place.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import posixpath
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeVar, overload

import anyio
import yaml
from capsulate import Capsulate, CapsulateError, Capsule
from inspect_ai.util import (
    ComposeConfig,
    ExecResult,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentLimits,
    SandboxTimeoutError,
    SandboxUnavailableError,
    is_compose_yaml,
    is_dockerfile,
    sandboxenv,
)
from pydantic import BaseModel, Field

from inspect_capsulate._docker import Container, DockerError, Project, exec_argv, pack
from inspect_capsulate._shell import CommandError, FileTooLarge, Result, Shell, capsule_ended, transient

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_TEMPLATE = "ubuntu-22.04-headless"
#: The size of each capsule when none is set: the API requires one, and every plan runs this one.
DEFAULT_SIZE = "1c2g"
DEFAULT_WORKING_DIR = "/workspace"
#: How often a running command checks whether Inspect cancelled it (one exec call waits at most this long).
CANCEL_POLL_SEC = 10
#: How long a snapshot delete is asked again while the capsules started from it are being removed.
SNAPSHOT_DELETE_WAIT_SEC = 150
_sleep = time.sleep
#: The compose files and Dockerfile Inspect looks for next to a task, as for its own `docker` sandbox.
CONFIG_FILES = ["compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml", "Dockerfile"]
#: The compose file made for a Dockerfile: Inspect's own, so a task behaves as it does on its `docker` sandbox.
DOCKERFILE_COMPOSE = """# made by inspect-capsulate for {dockerfile}, as Inspect's docker sandbox makes it
services:
  default:
    build:
      context: "."
      dockerfile: "{dockerfile}"
    command: "tail -f /dev/null"
    init: true
    network_mode: none
    stop_grace_period: 1s
"""
GENERATED_COMPOSE = ".capsulate-compose.yaml"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DENIED = re.compile(r"permission denied", re.IGNORECASE)
# Exit codes of the read and write scripts.
_IS_DIR, _MISSING, _NO_ACCESS, _TOO_LARGE = 21, 22, 23, 24
_WRITE_SCRIPT = (
    '[ -d "$1" ] && exit 21; d=$(dirname -- "$1"); mkdir -p -- "$d" 2>/dev/null; '
    'cat > "$1" 2>/dev/null || { [ -d "$1" ] && exit 21; exit 23; }'
)
_READ_SCRIPT = (
    '[ -d "$1" ] && exit 21; [ -e "$1" ] || exit 22; [ -r "$1" ] || exit 23; '
    's=$(wc -c < "$1") || exit 23; [ "$s" -gt "$2" ] && exit 24; base64 < "$1" || exit 23'
)


def _from_env(name: str, fallback: str | None = None) -> Any:
    return Field(default_factory=lambda: os.environ.get(name) or fallback)


class CapsulateSandboxConfig(BaseModel, frozen=True):
    """Settings of the capsules a task's samples run in (all optional)."""

    template: str = _from_env("CAPSULATE_TEMPLATE", DEFAULT_TEMPLATE)
    """Template id or alias each sample's capsule starts from (`CAPSULATE_TEMPLATE`, else ubuntu-22.04-headless)."""

    size: str = _from_env("CAPSULATE_SIZE", DEFAULT_SIZE)
    """Capsule size, such as `1c2g`, `2c4g` or `4c8g` (`CAPSULATE_SIZE`, else `1c2g`, which every plan runs)."""

    region: str | None = _from_env("CAPSULATE_REGION")
    """Region id (`CAPSULATE_REGION`, else any)."""

    working_dir: str = DEFAULT_WORKING_DIR
    """Where commands start and relative paths resolve, made in each new capsule. With `compose`, the default
    service's own working directory is used instead, as on Inspect's `docker` sandbox."""

    base_url: str | None = None
    """Capsulate API address (`CAPSULATE_BASE_URL`, else https://api.capsulate.dev)."""

    compose: str | None = None
    """A compose file or Dockerfile to run with Docker inside each capsule; commands then run in its default
    service. Relative to the current directory."""

    prebuild: bool = True
    """With a compose file or Dockerfile: build the images once per task in a capsule saved as a snapshot (billed by
    its stored bytes while the task runs, deleted at its end), so each sample's capsule starts with them built."""


def _resolve(config: SandboxEnvironmentConfigType | None) -> tuple[CapsulateSandboxConfig, str | ComposeConfig | None]:
    """The capsule settings, and the compose file, Dockerfile or `ComposeConfig` to run with Docker (None: none)."""
    if config is None:
        return CapsulateSandboxConfig(), None
    if isinstance(config, CapsulateSandboxConfig):
        return config, config.compose
    if isinstance(config, ComposeConfig):
        return CapsulateSandboxConfig(), config
    if isinstance(config, str):
        if is_dockerfile(config) or is_compose_yaml(config):
            return CapsulateSandboxConfig(), config
        raise ValueError(
            f"capsulate sandbox: {config!r} is not a compose file or Dockerfile; pass one of those, or a "
            'CapsulateSandboxConfig, for example sandbox=("capsulate", CapsulateSandboxConfig(size="2c4g"))'
        )
    if isinstance(config, BaseModel):
        cfg = CapsulateSandboxConfig(**config.model_dump())
        return cfg, cfg.compose
    raise TypeError(f"capsulate sandbox: unsupported config {type(config).__name__}")


def _config_key(config: SandboxEnvironmentConfigType | None) -> str:
    """Names a sandbox config. Inspect calls `task_init` and `task_cleanup` once per config of a run (with the task
    names "startup" and "shutdown"), so what a config started is found by this, not by task name."""
    cfg, source = _resolve(config)
    named = source.model_dump(mode="json") if isinstance(source, ComposeConfig) else source
    return json.dumps([cfg.model_dump(mode="json"), named], sort_keys=True)


_clients: dict[tuple[str, str | None], Capsulate] = {}
_clients_lock = threading.Lock()


def _client(base_url: str | None) -> Capsulate:
    key = os.environ.get("CAPSULATE_API_KEY", "").strip()
    if not key:
        raise ValueError("capsulate sandbox: set CAPSULATE_API_KEY (create a key at https://capsulate.dev, Settings, API & Keys)")
    url = base_url or os.environ.get("CAPSULATE_BASE_URL") or None
    with _clients_lock:
        client = _clients.get((key, url))
        if client is None:
            client = _clients[(key, url)] = Capsulate(key, base_url=url)
        return client


def _launch(client: Capsulate, cfg: CapsulateSandboxConfig, snapshot: str | None = None) -> Capsule:
    try:
        return client.capsules.launch(cfg.template, size=cfg.size, region=cfg.region, snapshot=snapshot, wait_timeout=180)
    except CapsulateError as e:
        if e.status == 403:
            raise RuntimeError(
                "Capsulate refused another capsule (the team's limit of capsules at once, or a size its plan does not "
                f"include): {e}. Lower --max-sandboxes, or buy credits or a plan in the dashboard."
            ) from e
        raise


# --- the record of launched capsules and snapshots, for task_cleanup and `inspect sandbox cleanup capsulate` ---------

_live: dict[str, tuple[str, str | None]] = {}  # capsule id -> (config key, base url)
_live_lock = threading.Lock()
_record_lock = threading.Lock()


def _record_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "inspect-capsulate" / "record.json"


def _record_read() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_record_path().read_text())
    except (FileNotFoundError, ValueError):
        data = {}
    return {"capsules": dict(data.get("capsules") or {}), "snapshots": dict(data.get("snapshots") or {})}


def _record_update(change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
    path = _record_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _record_lock:
            data = _record_read()
            change(data)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(path)
    except OSError as e:  # the record is a convenience for cleanup; never fail a sample over it
        logger.warning("capsulate sandbox: could not update %s: %s", path, e)


def _remember(capsule_id: str, config_key: str, task_name: str, base_url: str | None) -> None:
    with _live_lock:
        _live[capsule_id] = (config_key, base_url)
    entry = {"task": task_name, "base_url": base_url, "launched": int(time.time())}
    _record_update(lambda d: d["capsules"].update({capsule_id: entry}))


def _forget(capsule_id: str) -> None:
    with _live_lock:
        _live.pop(capsule_id, None)
    _record_update(lambda d: d["capsules"].pop(capsule_id, None))


def _destroy(client: Capsulate, capsule_id: str) -> None:
    try:
        client.capsules.destroy(capsule_id)
    except CapsulateError as e:
        if not capsule_ended(e):
            raise
    _forget(capsule_id)


# --- Docker: the build context, and images built once per task -------------------------------------------------------


@dataclass(frozen=True)
class _DockerSpec:
    #: The digest of the build context and compose file: names the compose project and its prebuilt snapshot.
    key: str
    archive: bytes
    #: The compose file's path inside the archive.
    compose_file: str
    #: Its text, where sample metadata variables (`SAMPLE_METADATA_<KEY>`) are looked for.
    text: str

    @property
    def project(self) -> str:
        return "inspect-" + self.key[:12]

    def marked_default(self) -> str | None:
        """The service marked `x-default: true` (read here: `docker compose config` leaves `x-` keys out)."""
        services = (yaml.safe_load(self.text) or {}).get("services") or {}
        return next((str(name) for name, info in services.items() if isinstance(info, dict) and info.get("x-default")), None)

    def metadata_env(self, metadata: dict[str, Any]) -> dict[str, str]:
        """The sample metadata the compose file names, as Inspect's `docker` sandbox passes it."""
        env = {f"SAMPLE_METADATA_{k.replace(' ', '_').upper()}": str(v) for k, v in metadata.items()}
        return {k: v for k, v in env.items() if k in self.text and _ENV_NAME.match(k)}


_specs: dict[str, _DockerSpec] = {}
_specs_lock = threading.Lock()


def _contexts(text: str, base: Path) -> list[Path]:
    """The local build contexts of a compose file, resolved against ``base``."""
    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"capsulate sandbox: the compose file is not valid YAML: {e}") from e
    found: list[Path] = []
    for service in (doc.get("services") or {}).values():
        build = (service or {}).get("build")
        if isinstance(build, str):
            context: str | None = build
        elif isinstance(build, dict):
            context = str(build.get("context") or ".")
        else:
            continue
        if not context or "://" in context or context.startswith("git@"):
            continue
        found.append((base / context).resolve())
    return found


def _common_root(paths: list[Path]) -> Path:
    return Path(os.path.commonpath([str(p) for p in paths]))


def _docker_spec(source: str | ComposeConfig) -> _DockerSpec:
    if isinstance(source, ComposeConfig):
        text = yaml.safe_dump(source.model_dump(mode="json", by_alias=True, exclude_none=True), sort_keys=False)
        cache_key = "config:" + text
    else:
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"capsulate sandbox: {source} not found")
        cache_key = "file:" + str(path)
    with _specs_lock:
        cached = _specs.get(cache_key)
    if cached is not None:
        return cached
    extra: dict[str, bytes] = {}
    root: Path | None
    if isinstance(source, ComposeConfig):
        contexts = _contexts(text, Path.cwd())
        root = _common_root([Path.cwd(), *contexts]) if contexts else None
        compose_file = (Path.cwd().relative_to(root) / GENERATED_COMPOSE).as_posix() if root else GENERATED_COMPOSE
        extra[compose_file] = text.encode()
    elif is_dockerfile(path.name):
        root = path.parent
        text = DOCKERFILE_COMPOSE.format(dockerfile=path.name)
        compose_file = GENERATED_COMPOSE
        extra[compose_file] = text.encode()
    else:
        text = path.read_text()
        root = _common_root([path.parent, *_contexts(text, path.parent)])
        compose_file = path.relative_to(root).as_posix()
    archive = pack(root, extra)
    key = hashlib.sha256(archive + b"\0" + compose_file.encode()).hexdigest()
    spec = _DockerSpec(key=key, archive=archive, compose_file=compose_file, text=text)
    with _specs_lock:
        _specs[cache_key] = spec
    return spec


@dataclass(frozen=True)
class _Prebuilt:
    snapshot: str
    #: The capsule it was taken from; a snapshot is deleted through it, also after it is gone.
    capsule: str
    config_key: str
    base_url: str | None


_prebuilt: dict[tuple[str, str, str | None, str | None], _Prebuilt] = {}
_prebuilt_lock = threading.Lock()


def _prebuild(capsule: Capsule, spec: _DockerSpec) -> str | None:
    """Build the images in ``capsule`` and snapshot it; the snapshot id, or None when the snapshot failed."""
    project = Project(Shell(capsule), spec.project, compose_file=spec.compose_file)
    project.wait_ready()
    project.upload(spec.archive)
    project.build()
    project.pull()
    project.settle()
    try:
        snap = capsule.snapshot(f"inspect-capsulate {spec.project}")
    except CapsulateError as e:
        if capsule_ended(e):
            raise
        logger.warning("capsulate sandbox: could not snapshot the built images (%s); each sample builds them itself", e)
        return None
    return str(snap["id"])


def _delete_snapshot(client: Capsulate, capsule_id: str, snapshot_id: str) -> None:
    """Delete a snapshot, asking again while the capsules just started from it are still being removed: until then
    production answers 502 (or 409), and the same delete passes a minute later (seen 2026-12-20)."""
    deadline = time.monotonic() + SNAPSHOT_DELETE_WAIT_SEC
    pause = 2.0
    while True:
        try:
            client.capsules.attach(capsule_id).delete_snapshot(snapshot_id)
            break
        except CapsulateError as e:
            if e.status == 404:
                break
            if not (transient(e) or e.status == 409 or e.status >= 500) or time.monotonic() + pause > deadline:
                raise
        _sleep(pause)
        pause = min(pause * 2, 15.0)
    _record_update(lambda d: d["snapshots"].pop(snapshot_id, None))


async def _thread(fn: Callable[[], T]) -> T:
    return await anyio.to_thread.run_sync(fn, abandon_on_cancel=True)


@sandboxenv(name="capsulate")
class CapsulateSandboxEnvironment(SandboxEnvironment):
    """A sample's sandbox: one Capsulate capsule (a KVM virtual machine with its own kernel), or one service of a
    compose project running with Docker inside it."""

    def __init__(
        self,
        capsule: Capsule,
        client: Capsulate,
        working_dir: str,
        *,
        shell: Shell | None = None,
        project: Project | None = None,
        container: Container | None = None,
    ) -> None:
        super().__init__()
        self.capsule = capsule
        self.client = client
        self.working_dir = working_dir
        self.shell = shell or Shell(capsule)
        #: With Docker: the compose project, and the service container this environment runs in.
        self.project = project
        self.container = container
        self.default_user = container.user if container else "root"

    # --- lifecycle ------------------------------------------------------------------

    @classmethod
    def config_files(cls) -> list[str]:
        return list(CONFIG_FILES)

    @classmethod
    def config_deserialize(cls, config: dict[str, Any]) -> BaseModel:
        return CapsulateSandboxConfig(**config)

    @classmethod
    def default_concurrency(cls) -> int | None:
        """The team's capsule limit (`GET /limits`), so an eval never asks for more capsules than it may run."""
        if not os.environ.get("CAPSULATE_API_KEY"):
            return None
        try:
            limit = _client(None).limits().get("maxConcurrent")
        except Exception as e:  # a limit we cannot read is not an error; Inspect then sets none
            logger.info("capsulate sandbox: could not read the team's capsule limit: %s", e)
            return None
        return int(limit) if isinstance(limit, int) and limit > 0 else None

    @classmethod
    async def task_init(cls, task_name: str, config: SandboxEnvironmentConfigType | None) -> None:
        """With a compose file or Dockerfile and `prebuild`: build the images once and keep a snapshot of them."""
        cfg, source = _resolve(config)
        if source is None or not cfg.prebuild:
            return
        spec = await _thread(lambda: _docker_spec(source))
        if "SAMPLE_METADATA_" in spec.text:
            return  # what it builds depends on each sample
        pk = (spec.key, cfg.template, cfg.region, cfg.base_url)
        with _prebuilt_lock:
            if pk in _prebuilt:
                return
        client = _client(cfg.base_url)
        key = _config_key(config)
        capsule = await _thread(lambda: _launch(client, cfg))
        _remember(capsule.id, key, task_name, cfg.base_url)
        try:
            snapshot = await _thread(lambda: _prebuild(capsule, spec))
        finally:
            with anyio.CancelScope(shield=True):
                await _thread(lambda: _destroy(client, capsule.id))
        if snapshot:
            with _prebuilt_lock:
                _prebuilt[pk] = _Prebuilt(snapshot, capsule.id, key, cfg.base_url)
            entry = {"capsule": capsule.id, "task": task_name, "base_url": cfg.base_url, "taken": int(time.time())}
            _record_update(lambda d: d["snapshots"].update({snapshot: entry}))

    @classmethod
    async def sample_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, metadata: dict[str, str]
    ) -> dict[str, SandboxEnvironment]:
        cfg, source = _resolve(config)
        client = _client(cfg.base_url)
        if source is not None:
            return await cls._docker_init(task_name, config, cfg, source, client, metadata)
        capsule = await _thread(lambda: _launch(client, cfg))
        _remember(capsule.id, _config_key(config), task_name, cfg.base_url)
        env = cls(capsule, client, cfg.working_dir)
        try:
            await env._prepare()
        except BaseException:
            with anyio.CancelScope(shield=True):
                await _thread(lambda: _destroy(client, capsule.id))
            raise
        return {"default": env}

    async def _prepare(self) -> None:
        res = await _thread(lambda: self.shell.run(["id", "-un"], cwd=self.working_dir, make_cwd=True, timeout=60))
        if res.exit_code != 0:
            raise RuntimeError(f"capsule {self.capsule.id} could not create {self.working_dir}: {res.stderr.strip()[:300]}")
        self.default_user = res.stdout.strip() or "root"

    @classmethod
    async def _docker_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        cfg: CapsulateSandboxConfig,
        source: str | ComposeConfig,
        client: Capsulate,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        spec = await _thread(lambda: _docker_spec(source))
        env_vars = spec.metadata_env(metadata)
        with _prebuilt_lock:
            pre = None if env_vars else _prebuilt.get((spec.key, cfg.template, cfg.region, cfg.base_url))
        if pre is not None:
            snapshot = pre.snapshot
            try:
                capsule = await _thread(lambda: _launch(client, cfg, snapshot=snapshot))
            except CapsulateError as e:
                # A snapshot is kept on one node; when that node is full (or the snapshot is gone), build here instead.
                logger.warning("capsulate sandbox: could not start from snapshot %s (%s); building in this sample", snapshot, e)
                pre = None
        if pre is None:
            capsule = await _thread(lambda: _launch(client, cfg))
        _remember(capsule.id, _config_key(config), task_name, cfg.base_url)
        shell = Shell(capsule)

        def start() -> tuple[Project, Result, dict[str, Container]]:
            project = Project(shell, spec.project, compose_file=spec.compose_file, env=env_vars)
            project.wait_ready()
            if pre is None:
                project.upload(spec.archive)
                project.build()
            up = project.up()
            return project, up, project.containers()

        try:
            project, up, containers = await _thread(start)
            running = {name: c for name, c in containers.items() if c.running}
            if not running:
                raise DockerError(f"capsule {capsule.id}: no service started:\n{(up.stderr or up.stdout).strip()[-3000:]}")
            marked = spec.marked_default()
            default = "default" if "default" in running else marked if marked in running else None
            if default is None:
                raise DockerError(
                    "No 'default' service found in the compose file. Name a service 'default' or add "
                    "'x-default: true' to one of the service definitions."
                )
        except BaseException:
            with anyio.CancelScope(shield=True):
                await _thread(lambda: _destroy(client, capsule.id))
            raise
        envs: dict[str, SandboxEnvironment] = {}
        for name in [default, *sorted(n for n in running if n != default)]:
            c = running[name]
            envs[name] = cls(capsule, client, c.working_dir, shell=shell, project=project, container=c)
        return envs

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        done: set[str] = set()
        for env in environments.values():
            if isinstance(env, CapsulateSandboxEnvironment) and env.capsule.id not in done:
                done.add(env.capsule.id)
                with anyio.CancelScope(shield=True):
                    await _thread(lambda e=env: _destroy(e.client, e.capsule.id))  # type: ignore[misc]

    @classmethod
    async def task_cleanup(cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool) -> None:
        """Remove the capsules this config's samples left (and with `prebuild`, the snapshot of its images)."""
        key = _config_key(config)
        with _live_lock:
            left = [(cid, url) for cid, (k, url) in _live.items() if k == key]
        with _prebuilt_lock:
            snaps = [(k, p) for k, p in _prebuilt.items() if p.config_key == key]
        if not cleanup:
            if left or snaps:
                logger.warning(
                    "capsulate sandbox: kept %d capsule(s) and %d snapshot(s): %s. Remove them with `inspect sandbox cleanup capsulate`.",
                    len(left),
                    len(snaps),
                    ", ".join([cid for cid, _ in left] + [p.snapshot for _, p in snaps]),
                )
            return
        for cid, url in left:
            try:
                await _thread(lambda c=cid, u=url: _destroy(_client(u), c))  # type: ignore[misc]
            except Exception as e:
                logger.warning("capsulate sandbox: could not remove capsule %s: %s", cid, e)
        for k, p in snaps:
            try:
                await _thread(lambda p=p: _delete_snapshot(_client(p.base_url), p.capsule, p.snapshot))  # type: ignore[misc]
            except Exception as e:
                logger.warning("capsulate sandbox: could not delete snapshot %s: %s", p.snapshot, e)
                continue
            with _prebuilt_lock:
                _prebuilt.pop(k, None)

    @classmethod
    async def cli_cleanup(cls, id: str | None) -> None:
        """Remove the capsules and snapshots this machine made and did not remove (all, or the one named)."""
        record = _record_read()
        if id:
            capsules = [] if id in record["snapshots"] else [id]
            snapshots = [id] if id in record["snapshots"] else []
        else:
            capsules, snapshots = list(record["capsules"]), list(record["snapshots"])
        for cid in capsules:
            url = (record["capsules"].get(cid) or {}).get("base_url")
            try:
                await _thread(lambda c=cid, u=url: _destroy(_client(u), c))  # type: ignore[misc]
                print(f"removed capsule {cid}")
            except Exception as e:
                print(f"could not remove capsule {cid}: {e}")
        for sid in snapshots:
            entry = record["snapshots"][sid]
            try:
                await _thread(lambda s=sid, e=entry: _delete_snapshot(_client(e.get("base_url")), str(e["capsule"]), s))  # type: ignore[misc]
                print(f"deleted snapshot {sid}")
            except Exception as e:
                print(f"could not delete snapshot {sid}: {e}")

    # --- commands -----------------------------------------------------------------------

    def _path(self, path: str) -> str:
        return path if path.startswith("/") else posixpath.join(self.working_dir, path)

    async def _run(self, argv: list[str], **kwargs: Any) -> Result:
        cancel = threading.Event()
        try:
            return await _thread(lambda: self.shell.run(argv, cancel=cancel, cancel_poll_sec=CANCEL_POLL_SEC, **kwargs))
        except CapsulateError as e:
            if capsule_ended(e):
                raise SandboxUnavailableError(
                    f"capsule {self.capsule.id} has ended (removed, or past its plan's time limit: 60 minutes on Free)"
                ) from e
            raise
        except CommandError as e:
            raise SandboxUnavailableError(str(e)) from e
        except BaseException:
            cancel.set()  # Inspect cancelled the sample: stop the command in the capsule too
            raise

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        argv = [str(a) for a in cmd]
        if env:
            bad = [k for k in env if not _ENV_NAME.match(k)]
            if bad:
                raise ValueError(f"invalid environment variable name(s): {bad}")
        workdir = self._path(cwd) if cwd else self.working_dir
        limit = SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
        if self.container is not None and self.project is not None:
            project, cid = self.project, self.container.id
            wrapped = bool(timeout) and await _thread(lambda: project.has_timeout(cid))
            host = exec_argv(cid, argv, user=user, cwd=workdir, env=env, stdin=input is not None, timeout=timeout if wrapped else None)
            # The image's `timeout` stops the command; this one only ends a `docker exec` that hangs.
            res = await self._run(host, timeout=int(timeout) + 10 if timeout else 0, stdin=input, max_output=limit)
            if timeout and res.exit_code in (124, 137, 143) and res.elapsed_sec >= timeout:
                raise SandboxTimeoutError(f"Command timed out after {timeout} seconds", (res.stdout + res.stderr) or None, reason="command")
        else:
            if env:
                argv = ["/usr/bin/env", "--", *(f"{k}={v}" for k, v in env.items()), *argv]
            res = await self._run(
                argv,
                timeout=int(timeout or 0),
                cwd=workdir,
                user=user if user and user != self.default_user else None,
                stdin=input,
                max_output=limit,
            )
        if res.timed_out:
            raise SandboxTimeoutError(f"Command timed out after {timeout} seconds", (res.stdout + res.stderr) or None, reason="command")
        code = 128 + 9 if res.exit_code is None else res.exit_code
        # `docker exec` writes its own failure to start the command to stdout.
        failure = res.stderr if self.container is None else res.stderr + res.stdout
        if code == 126 and _DENIED.search(failure):
            raise PermissionError(failure.strip())
        return ExecResult(success=code == 0, returncode=code, stdout=res.stdout, stderr=res.stderr)

    async def _script(
        self, script: str, args: list[str], *, user: str | None, stdin: bytes | None = None, max_output: int = 1 << 20
    ) -> Result:
        """A file script, as ``user``: in the service container with Docker, else in the capsule."""
        argv = ["/bin/sh", "-c", script, "sh", *args]
        if self.container is not None:
            host = exec_argv(self.container.id, argv, user=user, cwd=self.working_dir, stdin=stdin is not None)
            return await self._run(host, stdin=stdin, timeout=600, max_output=max_output)
        run_as = user if user and user != self.default_user else None
        return await self._run(argv, user=run_as, stdin=stdin, timeout=600, cwd=self.working_dir, max_output=max_output)

    # --- files ----------------------------------------------------------------------------

    def _through_files_api(self, user: str | None) -> bool:
        """Whether a file goes through the capsule's files API, which reads and writes as root."""
        return self.container is None and (user is None or user == self.default_user) and self.default_user == "root"

    async def _classify(self, path: str) -> str:
        [kind] = await _thread(lambda: self.shell.classify([path]))
        return kind

    async def write_file(self, file: str, contents: str | bytes, *, user: str | None = None) -> None:
        path = self._path(file)
        data = contents.encode("utf-8") if isinstance(contents, str) else contents
        if self._through_files_api(user):
            try:
                await _thread(lambda: self.shell.write(path, data))
                return
            except (CapsulateError, CommandError) as e:
                if isinstance(e, CapsulateError) and capsule_ended(e):
                    raise SandboxUnavailableError(f"capsule {self.capsule.id} has ended") from e
                kind = await self._classify(path)
                if kind == "dir":
                    raise IsADirectoryError(f"Failed to write file: {file} is a directory") from e
                if kind in ("unwritable_parent", "unreadable", "ok"):
                    raise PermissionError(f"Failed to write file: permission denied for {file}") from e
                raise
        res = await self._script(_WRITE_SCRIPT, [path], user=user, stdin=data)
        if res.exit_code == _IS_DIR:
            raise IsADirectoryError(f"Failed to write file: {file} is a directory")
        if res.exit_code == _NO_ACCESS:
            raise PermissionError(f"Failed to write file: permission denied for {file}")
        if res.exit_code != 0:
            raise RuntimeError(f"Failed to write file {file}: {(res.stderr or res.stdout).strip()[:300]}")

    @overload
    async def read_file(self, file: str, text: Literal[True] = True, *, user: str | None = None) -> str: ...

    @overload
    async def read_file(self, file: str, text: Literal[False], *, user: str | None = None) -> bytes: ...

    async def read_file(self, file: str, text: bool = True, *, user: str | None = None) -> str | bytes:
        path = self._path(file)
        limit = SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
        if self._through_files_api(user):
            try:
                data = await _thread(lambda: self.shell.read(path, limit=limit))
            except FileTooLarge as e:
                raise OutputLimitExceededError(SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR, None) from e
            except (CapsulateError, CommandError) as e:
                if isinstance(e, CapsulateError) and capsule_ended(e):
                    raise SandboxUnavailableError(f"capsule {self.capsule.id} has ended") from e
                kind = await self._classify(path)
                if kind == "dir":
                    raise IsADirectoryError(f"Failed to read file: {file} is a directory") from e
                if kind == "missing":
                    raise FileNotFoundError(f"File not found: {file}") from e
                if kind == "unreadable":
                    raise PermissionError(f"Failed to read file: permission denied for {file}") from e
                raise
        else:
            res = await self._script(_READ_SCRIPT, [path, str(limit)], user=user, max_output=limit * 2)
            if res.exit_code == _IS_DIR:
                raise IsADirectoryError(f"Failed to read file: {file} is a directory")
            if res.exit_code == _MISSING:
                raise FileNotFoundError(f"File not found: {file}")
            if res.exit_code == _NO_ACCESS:
                raise PermissionError(f"Failed to read file: permission denied for {file}")
            if res.exit_code == _TOO_LARGE:
                raise OutputLimitExceededError(SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR, None)
            if res.exit_code != 0:
                raise RuntimeError(f"Failed to read file {file}: {(res.stderr or res.stdout).strip()[:300]}")
            data = base64.b64decode("".join(res.stdout.split()))
        return data.decode("utf-8") if text else data
