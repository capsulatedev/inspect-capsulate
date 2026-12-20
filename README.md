# inspect-capsulate

Run [Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai) evaluations on [Capsulate](https://capsulate.dev).
Each sample gets its own Capsulate capsule: a KVM virtual machine with its own kernel, not a container, started in
about two seconds from a warm pool and destroyed when the sample ends. Tasks written for Inspect's `docker` sandbox
(a `Dockerfile` or `compose.yaml`) run unchanged, with Docker inside the capsule.

```sh
pip install inspect-capsulate
```

Python 3.11 or later (as Inspect AI itself), Inspect AI 0.3.298 or later in the 0.3 line, and the
[`capsulate`](https://pypi.org/project/capsulate/) SDK (installed with it). Installing the package registers the
`capsulate` sandbox with Inspect; nothing else to configure.

This package is made by Capsulate, the company that runs the service it connects to.

## Get a Capsulate API key

Sign up at [capsulate.dev](https://capsulate.dev): Linux capsules need no invite and no card. Create a key with the
scopes `capsule:create`, `capsule:read`, `capsule:exec` and `capsule:destroy` (dashboard, Settings, API & Keys) and
put it in the environment:

```sh
export CAPSULATE_API_KEY=...
```

## Run a task on Capsulate

Any task that uses a sandbox can run on Capsulate from the command line:

```sh
inspect eval my_task.py --sandbox capsulate --model anthropic/claude-sonnet-5-5
```

Or name it in the task:

```python
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import bash


@task
def hello() -> Task:
    return Task(
        dataset=[Sample(input="Run `uname -s` with bash and answer with what it prints.", target="Linux")],
        solver=[use_tools(bash()), generate()],
        scorer=includes(),
        sandbox="capsulate",
    )
```

With no configuration each sample runs in a plain `ubuntu-22.04-headless` capsule, as root, in `/workspace`. To
choose the capsule, pass a `CapsulateSandboxConfig`:

```python
from inspect_capsulate import CapsulateSandboxConfig

Task(..., sandbox=("capsulate", CapsulateSandboxConfig(size="2c4g", region="hel1")))
```

| Setting | Default | Meaning |
|---|---|---|
| `template` | `CAPSULATE_TEMPLATE`, else `ubuntu-22.04-headless` | Template id or alias each capsule starts from |
| `size` | `CAPSULATE_SIZE`, else `1c2g` (every plan runs it) | `1c2g`, `2c4g` or `4c8g` |
| `region` | `CAPSULATE_REGION`, else any | Region id, such as `hel1` or `fsn1` |
| `working_dir` | `/workspace` | Where commands start and relative paths resolve (plain capsules) |
| `compose` | none | A compose file or Dockerfile to run with Docker inside each capsule |
| `prebuild` | `true` | With `compose`: build the images once per task (see below) |
| `base_url` | `CAPSULATE_BASE_URL`, else `https://api.capsulate.dev` | The Capsulate API |

The environment variables also apply when the sandbox is chosen on the command line, where no config object can be
passed.

## Tasks with a Dockerfile or compose file

When a task's sandbox config is a `Dockerfile` or a compose file, or one sits next to the task (as Inspect's
`docker` sandbox looks for them), each sample's capsule runs it with Docker:

1. The folder holding the file (and any build context it names) is uploaded to the capsule, without `.git` folders.
2. The images are built or pulled inside the capsule (Docker Hub pulls go through `mirror.gcr.io`).
3. The services start with `docker compose up --wait`; commands and files then go to the default service (the one
   named `default`, or marked `x-default: true`) through `docker exec`, and every other service is a named sandbox
   of the sample, as on Inspect's `docker` sandbox.

A `Dockerfile` alone gets the same compose file Inspect's `docker` sandbox makes for it: one `default` service,
`init: true`, and **no network** (`network_mode: none`). Write a compose file to give it one.

Compose files may use sample metadata as `${SAMPLE_METADATA_<KEY>}`, as on Inspect's `docker` sandbox.

**Built once per task.** With `prebuild` (the default) the images are built once, in a capsule that is then saved as
a snapshot and removed; every sample's capsule starts from that snapshot with the images in place, so no sample
waits for a build. The snapshot is billed by its stored bytes while the task runs and is deleted when it ends. A
compose file that uses sample metadata is built in each sample instead. When a snapshot cannot be taken or started
from (a plan without snapshots, or a full node), each sample builds for itself and the eval goes on.

Not supported in 0.1.0: images that exist only on your machine (`x-local`), GPUs, and ports published to your
machine. A task that needs one of them still runs on Inspect's `docker` sandbox.

## Concurrency and limits

Inspect runs as many samples at once as your team may run capsules (`GET /limits`): one on Free. Lower it with
`--max-sandboxes`. A capsule over the team's limit is refused with a clear error, never left waiting.

| Limit | Value |
|---|---|
| A sample's capsule lifetime | your plan's capsule lifetime (60 minutes on Free); a sample that outlives it ends with `SandboxUnavailableError` |
| Command output | Inspect's 10 MiB per stream; the last bytes are kept |
| File reads | Inspect's 100 MiB per file |
| A command's timeout | enforced inside the capsule or container: the whole process group is stopped |

## Cleaning up

Each sample's capsule is destroyed when the sample ends, and anything left (an interrupted eval) when the task ends.
With `--no-sandbox-cleanup` they are kept for you to look at, and listed in the log. Remove them, and any snapshot an
interrupted task left, with:

```sh
inspect sandbox cleanup capsulate          # everything this machine launched and did not remove
inspect sandbox cleanup capsulate <id>     # one capsule or snapshot
```

The list is kept in `~/.cache/inspect-capsulate/record.json` (`XDG_CACHE_HOME` moves it).

## What it sends and stores

- To the Capsulate API only (`api.capsulate.dev`, or `base_url`), with your key: launches, commands, files, the
  build context of a Docker task, snapshots and destroys. The key is read from `CAPSULATE_API_KEY` and never written
  anywhere.
- On your machine: the record of capsule and snapshot ids above, nothing else.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md). Issues: https://github.com/capsulatedev/inspect-capsulate/issues.
Licensed under MIT.
