# Contributing to inspect-capsulate

This repository is published from Capsulate's main repository, where the package is developed and tested with the
Capsulate API it calls. Issues and pull requests here are welcome: a maintainer applies an accepted change there and
it comes back here with the next sync, credited to you.

## Set up a checkout

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
```

The Docker tests need Docker running on your machine (they skip without it).

## Change the package

- `inspect_capsulate/sandbox.py` is the `capsulate` sandbox: the config, the lifecycle Inspect calls (`task_init`,
  `sample_init`, `sample_cleanup`, `task_cleanup`, `cli_cleanup`), `exec()`, `write_file()` and `read_file()`, for a
  plain capsule and for a service container with Docker.
- `inspect_capsulate/_shell.py` runs commands as jobs inside a capsule: one exec call starts a job and waits up to
  60 seconds for it, longer jobs are checked on in further calls, a timeout stops the whole process group, and a call
  the network dropped is checked before anything runs again, so a command never runs twice. Large commands, stdin,
  output and files go through the files API in parts.
- `inspect_capsulate/_docker.py` is Docker inside a capsule: the build context packed and unpacked, `docker compose`
  build, pull and up, the containers by service, and `docker exec` arguments.
- `tests/fake_api.py` is a stand-in for the Capsulate API that runs each exec on this machine; with Docker running
  here, that machine's Docker stands in for the capsule's.

Capsulate keeps one copy of `_shell.py`, `_docker.py` and `fake_api.py` for all its Python integrations; change them
there.

## Run checks

```sh
ruff check . && ruff format --check .
mypy
pytest
```

| Test | What it proves |
|---|---|
| `tests/test_self_check.py` | Inspect's own sandbox self-check on plain capsules, on the stand-in API |
| `tests/test_self_check_docker.py` | the same self-check through Docker, accounts included (needs Docker) |
| `tests/test_sandbox.py` | launch settings, cleanup by config, the record, `cli_cleanup`, the team limit, a refused launch, an ended capsule, cancellation, large output and files |
| `tests/test_docker.py` | compose services and the default one, sample metadata, the build once per task and its snapshot, the fall back to building in each sample, and an Inspect eval to a score for a Dockerfile and a compose task (needs Docker) |
| `tests/test_live_*.py` (live) | the self-check on a real capsule, and both evals to a score on Capsulate itself |

Three self-check tests are marked as expected failures: commands run as root (on a headless capsule and in the test
image), and root reads and writes files whatever their mode. The marks are not strict, so the same checks pass for an
image with another user.

## Live check

Launches small Linux capsules one at a time for about ten minutes (a few credits) and removes them, and the Docker
task's snapshot. Use a development team's key:

```sh
CAPSULATE_LIVE=1 CAPSULATE_API_KEY=... pytest -m live -v
```

Optional: `CAPSULATE_LIVE_TEMPLATE` (default `ubuntu-22.04-headless`) and `CAPSULATE_BASE_URL`. It never prints the
key.

## Release

Set the new version in `inspect_capsulate/_version.py`, add its section to `CHANGELOG.md`, and tag the commit on
`main` as `v<version>`. The release workflow runs the tests, builds the package and publishes it to PyPI through
trusted publishing.
