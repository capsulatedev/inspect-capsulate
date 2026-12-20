"""A one-sample task that answers from its sandbox, for the eval tests (on the stand-in API, and live)."""

from __future__ import annotations

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import SandboxEnvironmentType, sandbox


@solver
def answer_from_sandbox() -> Solver:
    """Computes the answer in the sandbox and checks a file round trip, with no model call."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await sandbox().write_file("question.txt", "6 * 7")
        res = await sandbox().exec(["sh", "-c", 'echo "$(( $(cat question.txt) ))"'])
        state.output = ModelOutput.from_content(model="sandbox", content=res.stdout.strip() if res.success else res.stderr)
        return state

    return solve


def run(sandbox_spec: SandboxEnvironmentType, name: str, log_dir: str) -> EvalLog:
    task = Task(
        dataset=[Sample(input="What is 6 * 7?", target="42", metadata={"label": "seven"})],
        solver=answer_from_sandbox(),
        scorer=includes(),
        sandbox=sandbox_spec,
        name=name,
    )
    [log] = eval(task, model="mockllm/model", display="none", log_dir=log_dir)
    return log


def accuracy(log: EvalLog) -> float:
    assert log.status == "success", log.error
    assert log.results is not None
    return float(log.results.scores[0].metrics["accuracy"].value)
