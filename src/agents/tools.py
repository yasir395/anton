"""Runs a service's allowed commands from its folder."""

from collections.abc import Mapping
from collections.abc import Sequence
import pathlib
import re
import subprocess

# A whole test suite, e.g. silver-data-pipeline's ~11 minutes, must fit.
SERVICE_COMMAND_TIMEOUT_SECONDS = 1800
_SERVICE_OUTPUT_TAIL = 20_000
# The service's commands run in a shell; added arguments must not chain
# or redirect another command onto them.
_SHELL_OPERATORS = re.compile(r"[;&|<>`$\r\n]")


class ToolError(Exception):
    """A tool call the model got wrong; reported back to it, not raised."""


class ServiceShell:
    """Runs a service's allowed commands from its folder under `root`.

    Claude Code's permissions deny `cd <service> && <command>`, and test
    commands such as `docker run -v .:/src ...` only work from the
    service's folder, so the pipeline runs them there itself.

    Attributes:
        root: The folder holding one checkout per service.
        commands: Each service's allowed commands; a call may add
            arguments without shell operators.
    """

    def __init__(
        self, root: pathlib.Path, commands: Mapping[str, Sequence[str]]
    ) -> None:
        self.root = root.resolve()
        self.commands = commands

    def run(self, service: str, command: str) -> str:
        """Runs `command` in `service`'s folder; returns exit code and output.

        Raises:
            ToolError: An unknown service, a command not allowed for it, or
                added arguments with shell operators.
        """
        if service not in self.commands:
            raise ToolError(f"unknown service {service}")
        added = next(
            (
                command[len(allowed) :]
                for allowed in self.commands[service]
                if command == allowed or command.startswith(f"{allowed} ")
            ),
            None,
        )
        if added is None:
            raise ToolError(
                f"command not allowed for {service}: {command}; allowed:"
                f" {list(self.commands[service])}"
            )
        if _SHELL_OPERATORS.search(added):
            raise ToolError("added arguments may not contain shell operators")
        try:
            # The command itself is the maintainer's (repo map, config).
            completed = subprocess.run(
                command,
                shell=True,
                cwd=self.root / service,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SERVICE_COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError(
                f"timed out after {SERVICE_COMMAND_TIMEOUT_SECONDS}s"
            ) from exc
        output = completed.stdout + completed.stderr
        return f"exit {completed.returncode}\n{output[-_SERVICE_OUTPUT_TAIL:]}"
