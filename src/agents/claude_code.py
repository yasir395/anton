"""Runs agents through Claude Code (Agent SDK) on the user's subscription."""

import asyncio
from collections import abc
import json
import logging
import os
import pathlib
import platform
import shutil
import subprocess

import anyio
from anyio import to_thread
import claude_agent_sdk

from src import databases
from src.agents import base_runner
from src.agents import tools

logger = logging.getLogger(__name__)

# In headless mode these beat the subscription login and silently bill an
# API. Blanked, not removed: the SDK merges its env over the inherited one.
_BLANK_API_AUTH = {
    name: ""
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    )
}


# Plugins the host would add, e.g. a terminal app's: agents load only the
# repo's, so they behave the same on any host.
_NO_HOST_PLUGINS = {"CLAUDE_CODE_PLUGIN_DIRS": ""}

# The language servers (Step 13), loaded only for a trusted checkout: a
# server runs the repo's build tooling.
LSP_PLUGIN = pathlib.Path(__file__).parent / "lsp"
_LSP_HINT = (
    "LSP diagnostics are hints (a language server may not see a service's"
    " virtualenv or build); the service's test and lint commands decide."
)
# gopls runs the go command, so it needs it on PATH too.
_ALSO_NEEDED = {"go": ["go"]}


# How Claude Code reports a --resume session that does not exist.
_NO_SESSION = "No conversation found with session ID"

# Scoped to the working directory: a bare rule lets the agent read and write
# anywhere this user can, e.g. other repos' .env files.
_READ_TOOLS = ["Read(./**)", "Glob(./**)", "Grep(./**)"]
_EDIT_TOOLS = ["Edit(./**)", "Write(./**)"]
# The read-only query tool, served in-process; named as Claude Code sees it.
_QUERY_TOOL = "mcp__db__query"
# Runs a service's allowed commands from its folder (tools.ServiceShell).
_RUN_TOOL = "mcp__repo__run"
# The tool a run with a schema submits its final answer through.
_ANSWER_TOOL = "StructuredOutput"
# An agent told it can never pass gives up with no answer, so it learns the
# checks are bounded (probed 2026-11-27).
_NOT_DONE = """\
Not accepted yet (check {count} of {limit}): the pipeline ran the checks \
and they fail. Fix what fails, then submit your answer again. If a failure \
is not yours to fix, say why in your answer and submit it; after {limit} \
checks it is accepted as it is.

{failures}"""

# The interactive login, and the token `claude setup-token` makes for
# headless use (CLAUDE_CODE_OAUTH_TOKEN); both need a subscription.
_SUBSCRIPTION_LOGINS = {"claude.ai", "oauth_token"}


def _cli() -> str:
    # The binary the SDK runs: the one bundled in its wheel, else the one
    # installed on PATH. Only the bundled one exists in the Docker image.
    name = "claude.exe" if platform.system() == "Windows" else "claude"
    bundled = pathlib.Path(claude_agent_sdk.__path__[0]) / "_bundled" / name
    return str(bundled) if bundled.is_file() else "claude"


def check_subscription_auth() -> None:
    """Checks Claude Code is logged in with a Claude subscription.

    Raises:
        RuntimeError: It is logged out or uses another auth method.
    """
    status = subprocess.run(
        [_cli(), "auth", "status"],
        capture_output=True,
        text=True,
        env={**os.environ, **_BLANK_API_AUTH},
        check=False,
    )
    method = json.loads(status.stdout).get("authMethod")
    if method not in _SUBSCRIPTION_LOGINS:
        raise RuntimeError(
            f"Claude Code is not using a subscription login: {method}"
        )


def check_language_servers(repo_map: dict) -> None:
    """Checks each repo-map language's language server is on PATH.

    A language the plugin has no server for is not checked.

    Raises:
        RuntimeError: A server, or a tool it runs, is missing; agents would
            otherwise see less of the code without saying so.
    """
    plugin = LSP_PLUGIN / ".claude-plugin" / "plugin.json"
    servers = json.loads(plugin.read_text(encoding="utf-8"))["lspServers"]
    needed = {
        language: [server["command"], *_ALSO_NEEDED.get(language, [])]
        for server in servers.values()
        for language in server["extensionToLanguage"].values()
    }
    missing = sorted(
        {
            f"{language}: {binary}"
            for service in repo_map["services"].values()
            for language in [service.get("language")]
            for binary in needed.get(language, [])
            if shutil.which(binary) is None
        }
    )
    if missing:
        raise RuntimeError(
            "language servers missing from PATH (Step 13): "
            + ", ".join(missing)
        )


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


class _Hooks:
    """One run's hooks: the tool audit, the edit scope and the answer check."""

    def __init__(
        self,
        root: pathlib.Path,
        edit: base_runner.EditScope | None,
        timeout_seconds: float,
    ) -> None:
        self.root = root
        self.edit = edit
        self.timeout_seconds = timeout_seconds
        self.checks = 0

    def matchers(self) -> dict:
        """Returns the hooks for `ClaudeAgentOptions.hooks`."""
        audit = [claude_agent_sdk.HookMatcher(hooks=[self._audit])]
        matchers: dict = {"PostToolUse": audit, "PostToolUseFailure": audit}
        if self.edit is None:
            return matchers
        matchers["PreToolUse"] = [
            claude_agent_sdk.HookMatcher(
                matcher="Edit|Write", hooks=[self._scope], on_failure="block"
            )
        ]
        if self.edit.check:
            matchers["PreToolUse"].append(
                claude_agent_sdk.HookMatcher(
                    matcher=_ANSWER_TOOL,
                    hooks=[self._check],
                    timeout=self.timeout_seconds,
                )
            )
        return matchers

    async def _audit(self, data: dict, *_: object) -> dict:
        # Never the input or output: they may hold code, data or secrets.
        logger.info(
            "tool_call",
            extra={
                "tool": data["tool_name"],
                "ok": data["hook_event_name"] == "PostToolUse",
                "duration_ms": data.get("duration_ms"),
            },
        )
        return {}

    async def _scope(self, data: dict, *_: object) -> dict:
        path = (self.root / data["tool_input"]["file_path"]).resolve()
        folders = [folder.resolve() for folder in self.edit.folders]
        if any(path.is_relative_to(folder) for folder in folders):
            return {}
        return _deny(
            f"{path} is outside the folders this stage may edit: "
            + ", ".join(str(folder) for folder in folders)
        )

    async def _check(self, data: dict, *_: object) -> dict:
        if self.checks == base_runner.MAX_CHECKS:
            return {}
        failures = await to_thread.run_sync(self.edit.check, data["tool_input"])
        logger.info(
            "answer_checked",
            extra={"check": self.checks + 1, "passed": failures is None},
        )
        if failures is None:
            return {}
        self.checks += 1
        return _deny(
            _NOT_DONE.format(
                count=self.checks,
                limit=base_runner.MAX_CHECKS,
                failures=failures,
            )
        )


class ClaudeCodeRunner(base_runner.AgentRunner):
    """Runs a Claude Code agent through the Agent SDK."""

    def __init__(  # noqa: PLR0913 - one setting each, all from config
        self,
        model: str,
        max_turns: int,
        allowed_commands: abc.Sequence[str] = (),
        timeout_minutes: float = base_runner.TIMEOUT_MINUTES,
        repo_settings: bool = True,
        *,
        databases: dict[str, databases.ReadOnlyDatabase] | None = None,
        service_commands: dict[str, list[str]] | None = None,
        effort: str | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_turns = max_turns
        self.allowed_commands = allowed_commands
        self.timeout_minutes = timeout_minutes
        self.repo_settings = repo_settings
        # What the agent may query read-only, by name.
        self.databases = databases or {}
        # What it may run in each service's folder.
        self.service_commands = service_commands or {}
        # The folder of the current run, which holds the services.
        self.root = pathlib.Path(".")

    async def _query(self, args: dict) -> dict:
        """Answers the query tool: rows, or the error for the model to fix."""
        database = self.databases.get(args["database"])
        if database is None:
            text, failed = f"unknown database {args['database']}", True
        else:
            try:
                text, failed = database.query(args["sql"]), False
            except ValueError as error:
                text, failed = str(error), True
        return {"content": [{"type": "text", "text": text}], "is_error": failed}

    async def _run(self, args: dict) -> dict:
        """Answers the run tool: exit code and output, or why it was refused."""
        shell = tools.ServiceShell(self.root, self.service_commands)
        try:
            text, failed = (
                await to_thread.run_sync(
                    shell.run, args["service"], args["command"]
                ),
                False,
            )
        except tools.ToolError as error:
            text, failed = str(error), True
        return {"content": [{"type": "text", "text": text}], "is_error": failed}

    def _servers(self) -> dict:
        servers = {}
        if self.databases:
            query = claude_agent_sdk.tool(
                "query",
                "Runs one read-only SQL statement (SELECT, WITH, EXPLAIN,"
                " SHOW) on a named database and returns at most 200 rows.",
                {"database": str, "sql": str},
            )(self._query)
            servers["db"] = claude_agent_sdk.create_sdk_mcp_server(
                "db", tools=[query]
            )
        if self.service_commands:
            run = claude_agent_sdk.tool(
                "run",
                "Runs one of a service's allowed commands from that"
                " service's folder (arguments may be added) and returns"
                " its exit code and output.",
                {"service": str, "command": str},
            )(self._run)
            servers["repo"] = claude_agent_sdk.create_sdk_mcp_server(
                "repo", tools=[run]
            )
        return servers

    def run(
        self,
        prompt: str,
        cwd: pathlib.Path,
        schema: dict | None = None,
        edit: base_runner.EditScope | None = None,
        resume: str | None = None,
    ) -> base_runner.AgentResult:
        """Runs `prompt` in `cwd`; see `AgentRunner.run`.

        Raises:
            base_runner.SessionNotFoundError: `resume` names no session.
            claude_agent_sdk.ClaudeSDKError: Claude Code could not run.
            RuntimeError: It finished without a result.
        """
        self.root = cwd.resolve()
        options = claude_agent_sdk.ClaudeAgentOptions(
            # Resolved: with a Windows short path (USERNA~1) Claude Code
            # sees every file as outside cwd and denies edits.
            cwd=cwd.resolve(),
            model=self.model,
            effort=self.effort,
            max_turns=self.max_turns,
            resume=resume,
            # Nobody is there to approve a tool call, so deny instead of ask.
            permission_mode="dontAsk",
            # dontAsk denies every tool not listed, reading included.
            allowed_tools=_READ_TOOLS
            + (["LSP"] if self.repo_settings else [])
            + (_EDIT_TOOLS if edit is not None else [])
            + [
                f"{shell}({pattern})"
                for command in self.allowed_commands
                # Claude Code runs commands with PowerShell on Windows.
                for shell in ("Bash", "PowerShell")
                for pattern in (command, f"{command} *")
            ]
            + ([_QUERY_TOOL] if self.databases else [])
            + ([_RUN_TOOL] if self.service_commands else []),
            # In-process, so strict_mcp_config still keeps out every other
            # MCP server.
            mcp_servers=self._servers(),
            # The target repo's settings apply, not the maintainer's, unless
            # its author is untrusted (repo_settings off): then none do.
            setting_sources=["project"] if self.repo_settings else [],
            strict_mcp_config=True,
            extra_args={"disable-slash-commands": None},
            plugins=[{"type": "local", "path": str(LSP_PLUGIN.resolve())}]
            if self.repo_settings
            else [],
            # Without one, Claude Code's system prompt is empty.
            system_prompt=_LSP_HINT if self.repo_settings else None,
            env={**_BLANK_API_AUTH, **_NO_HOST_PLUGINS},
            hooks=_Hooks(
                cwd.resolve(), edit, self.timeout_minutes * 60
            ).matchers(),
            # Claude Code rejects a schema declaring draft 2020-12.
            output_format=None
            if schema is None
            else {
                "type": "json_schema",
                "schema": {k: v for k, v in schema.items() if k != "$schema"},
            },
        )
        logger.info(
            "agent_started",
            extra={
                "provider": "claude-code",
                "model": self.model,
                "effort": self.effort,
                "edit": edit is not None,
                "resumed": resume is not None,
            },
        )
        try:
            message = self._final(prompt, options)
        except claude_agent_sdk.ResultError as error:
            if resume and _NO_SESSION in str(error):
                raise base_runner.SessionNotFoundError(resume) from error
            raise
        except claude_agent_sdk.ProcessError as error:
            # The process itself died (e.g. 0xC0000409 on Windows), not the
            # task; a second crash halts the ticket.
            logger.warning("agent_crashed", extra={"error": str(error)})
            message = self._final(prompt, options)
        if message is None:
            # The usage is lost with the process.
            result = base_runner.AgentResult(
                output=None, error=base_runner.timed_out(self.timeout_minutes)
            )
        else:
            result = self._to_result(message, structured=schema is not None)
        logger.info(
            "agent_finished",
            extra={
                "provider": "claude-code",
                "model": self.model,
                "session_id": message and message.session_id,
                "error": result.error,
                "tokens_in": result.tokens_in,
                "tokens_out": result.tokens_out,
                "cost_usd": result.cost_usd,
                "duration_ms": result.duration_ms,
                # With resume, the prompt is the follow-up message.
                "prompt_sha256": base_runner.digest(prompt),
                "output_sha256": base_runner.digest(result.output),
            },
        )
        return result

    def _final(
        self, prompt: str, options: claude_agent_sdk.ClaudeAgentOptions
    ) -> claude_agent_sdk.ResultMessage | None:
        return asyncio.run(
            self._final_result(prompt, options, self.timeout_minutes * 60)
        )

    async def _final_result(
        self,
        prompt: str,
        options: claude_agent_sdk.ClaudeAgentOptions,
        seconds: float,
    ) -> claude_agent_sdk.ResultMessage | None:
        result = None
        # anyio, not asyncio.wait_for: only an anyio cancel scope lets the SDK
        # terminate the Claude Code process instead of orphaning it.
        with anyio.move_on_after(seconds) as deadline:
            try:
                async for message in claude_agent_sdk.query(
                    prompt=prompt, options=options
                ):
                    if isinstance(message, claude_agent_sdk.ResultMessage):
                        result = message
            except claude_agent_sdk.ResultError:
                # The CLI exits non-zero after an error result; it says why.
                if result is None:
                    raise
        if deadline.cancelled_caught:
            return None
        if result is None:
            raise RuntimeError("Claude Code finished without a result")
        return result

    def _to_result(
        self, message: claude_agent_sdk.ResultMessage, structured: bool
    ) -> base_runner.AgentResult:
        # `usage` is only the last model call's; this is every model's,
        # subagents included (probed 2026-11-28).
        models = (message.model_usage or {}).values()
        output = message.structured_output if structured else message.result
        error = None
        if message.is_error or message.subtype != "success":
            details = "; ".join(message.errors or []) or message.result
            error = f"{message.subtype}: {details}"
        elif output is None:
            error = "no output matching the schema"
        return base_runner.AgentResult(
            output=output,
            error=error,
            # Cached input is still input the model read.
            tokens_in=sum(
                model["inputTokens"]
                + model["cacheCreationInputTokens"]
                + model["cacheReadInputTokens"]
                for model in models
            ),
            tokens_out=sum(model["outputTokens"] for model in models),
            cost_usd=message.total_cost_usd or 0.0,
            duration_ms=message.duration_ms,
            session_id=message.session_id,
        )
