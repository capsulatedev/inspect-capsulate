"""A Dockerfile task and a compose task, each run to a score on Capsulate itself through Inspect's own eval loop.

The Dockerfile task builds its image once in a capsule, snapshots it, starts its sample from the snapshot, and deletes
the snapshot at the end; the compose task reads sample metadata, so its sample builds in its own capsule. Set
CAPSULATE_LIVE=1 and CAPSULATE_API_KEY (Free is enough: one capsule at a time)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import skip_unless_live
from evals import accuracy, run

import inspect_capsulate.sandbox as sandbox_mod
from inspect_capsulate.sandbox import _record_read

pytestmark = [pytest.mark.live, skip_unless_live]

HERE = Path(__file__).parent / "docker"


@pytest.mark.parametrize("config", ["Dockerfile", "compose.yaml"])
def test_live_eval_runs_to_a_score(config: str, tmp_path: Path) -> None:
    log = run(("capsulate", str(HERE / config)), f"live-{config}", str(tmp_path / "logs"))
    assert accuracy(log) == 1.0
    assert sandbox_mod._live == {}, "every capsule is removed"
    assert _record_read() == {"capsules": {}, "snapshots": {}}, "and every snapshot deleted"
