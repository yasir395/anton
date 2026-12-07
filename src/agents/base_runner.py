"""Contract every agent runner implements."""

from collections import abc
import dataclasses
import hashlib
import json
import pathlib

# A run still going after this is treated as stuck and stopped.
TIMEOUT_MINUTES = 60
# How often one run's final answer may be sent back by its check.
MAX_CHECKS = 3


def digest(value: str | dict | None) -> str:
    """Returns the SHA-256 of a prompt or answer, for the audit trail.

    A dict is hashed as JSON with sorted keys, so equal answers always get
    the same digest; the text itself is never logged.
    """
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False)
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def timed_out(minutes: float) -> str:
    """Returns the error of a run stopped after `minutes`."""
    return f"timed_out: no answer in {minutes:g} minutes"


@dataclasses.dataclass
class AgentResult:
    """Outcome of one agent run.

    An `error` is an expected failure, such as hitting the turn limit or not
    matching the schema. A runner that cannot run at all raises instead.
    """

    output: str | dict | None
    error: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    # The session a later run can resume.
    session_id: str | None = None


@dataclasses.dataclass(frozen=True)
class EditScope:
    """What an agent may edit, and what its final answer must pass.

    Attributes:
        folders: The only folders it may create or change files in.
        check: Given the final answer, returns why the work is not done, or
            None. A failure is sent back to the agent, at most `MAX_CHECKS`
            times; then the answer is accepted as it is.
    """

    folders: tuple[pathlib.Path, ...]
    check: abc.Callable[[dict], str | None] | None = None


class SessionNotFoundError(Exception):
    """The session to resume is gone, e.g. cleaned up; start a new one."""


class AgentRunner:
    """Runs a model as an agent on one task."""

    # The commands the agent may run, each with or without arguments.
    allowed_commands: abc.Sequence[str] = ()
    # What it may run from each service's folder (tools.ServiceShell).
    service_commands: dict[str, list[str]] = {}  # noqa: RUF012 - read only

    def run(
        self,
        prompt: str,
        cwd: pathlib.Path,
        schema: dict | None = None,
        edit: EditScope | None = None,
        resume: str | None = None,
    ) -> AgentResult:
        """Runs `prompt` with `cwd` as the agent's working directory.

        Args:
            prompt: The task, or with `resume`, the next message.
            cwd: The directory the agent reads, and may edit, files in.
            schema: A JSON Schema the final answer must match; the answer is
                then returned as a dict.
            edit: Lets the agent edit files in its folders, and checks its
                answer; otherwise it only reads. Allowed commands run
                either way.
            resume: An earlier run's `session_id` to continue, in the same
                `cwd`.

        Raises:
            SessionNotFoundError: The session to resume no longer exists.
        """
        raise NotImplementedError
