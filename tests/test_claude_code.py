import asyncio
import json
import logging
import pathlib
import subprocess
from unittest import mock

import claude_agent_sdk
import pytest

from src.agents import base_runner
from src.agents import claude_code

# The last model call alone; model_usage holds the whole run's.
USAGE = {
    "input_tokens": 1,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
    "output_tokens": 1,
}
# The main loop's model and a subagent's.
MODEL_USAGE = {
    "claude-sonnet-5-5": {
        "inputTokens": 2,
        "cacheCreationInputTokens": 100,
        "cacheReadInputTokens": 50,
        "outputTokens": 7,
    },
    "claude-haiku-5-5": {
        "inputTokens": 3,
        "cacheCreationInputTokens": 20,
        "cacheReadInputTokens": 10,
        "outputTokens": 4,
    },
}


def result_message(**fields):
    defaults = {
        "subtype": "success",
        "duration_ms": 1200,
        "duration_api_ms": 1000,
        "is_error": False,
        "num_turns": 1,
        "session_id": "session-1",
        "total_cost_usd": 0.25,
        "usage": USAGE,
        "model_usage": MODEL_USAGE,
        "result": "done",
    }
    return claude_agent_sdk.ResultMessage(**{**defaults, **fields})


def fake_query(*messages, then_raise=None):
    calls = []

    async def query(*, prompt, options):
        calls.append((prompt, options))
        for message in messages:
            yield message
        if then_raise is not None:
            raise then_raise

    return query, calls


def test_run_that_hangs_is_stopped_and_cleaned_up():
    closed = []

    async def query(*, prompt, options):
        try:
            await asyncio.sleep(60)
            yield result_message()
        finally:
            # Where the SDK terminates the Claude Code process.
            closed.append(True)

    runner = claude_code.ClaudeCodeRunner("m", 10, timeout_minutes=0.001)
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        result = runner.run("Do it", pathlib.Path("repo"))

    assert (result.output, result.error) == (
        None,
        "timed_out: no answer in 0.001 minutes",
    )
    assert closed == [True]


def test_run_logs_audit_hashes_of_the_prompt_and_answer(caplog):
    caplog.set_level(logging.INFO)

    run(result_message(structured_output={"b": 1, "a": 2}), schema={})

    [event] = [r for r in caplog.records if r.msg == "agent_finished"]
    assert event.prompt_sha256 == base_runner.digest("Do it")
    assert event.output_sha256 == base_runner.digest({"a": 2, "b": 1})
    assert "Do it" not in str(vars(event))


def test_run_resumes_the_session_and_reports_it():
    query, calls = fake_query(result_message(session_id="s1"))
    runner = claude_code.ClaudeCodeRunner("m", 10)
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        result = runner.run("More", pathlib.Path("repo"), resume="s1")

    assert calls[0][1].resume == "s1"
    assert result.session_id == "s1"


def test_resuming_a_missing_session_raises_session_not_found():
    missing = claude_agent_sdk.ResultError(
        "No conversation found with session ID: s1"
    )
    query, _ = fake_query(then_raise=missing)
    runner = claude_code.ClaudeCodeRunner("m", 10)
    with (
        mock.patch.object(claude_code.claude_agent_sdk, "query", query),
        pytest.raises(base_runner.SessionNotFoundError),
    ):
        runner.run("More", pathlib.Path("repo"), resume="s1")


def crashing(times):
    calls = []

    async def query(*, prompt, options):
        calls.append(options)
        if len(calls) <= times:
            raise claude_agent_sdk.ProcessError("crashed", exit_code=3221226505)
        yield result_message()

    return query, calls


def test_a_crashed_claude_code_process_runs_once_more():
    query, calls = crashing(times=1)
    runner = claude_code.ClaudeCodeRunner("m", 10)
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        result = runner.run("Do it", pathlib.Path("repo"), resume="s1")

    assert result.error is None
    assert [options.resume for options in calls] == ["s1", "s1"]


def test_a_second_crash_is_raised():
    query, _ = crashing(times=2)
    runner = claude_code.ClaudeCodeRunner("m", 10)
    with (
        mock.patch.object(claude_code.claude_agent_sdk, "query", query),
        pytest.raises(claude_agent_sdk.ProcessError),
    ):
        runner.run("Do it", pathlib.Path("repo"))


def run(*messages, schema=None, then_raise=None, edit=None, **settings):
    query, calls = fake_query(*messages, then_raise=then_raise)
    runner = claude_code.ClaudeCodeRunner("claude-opus-5-5", 10, **settings)
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        result = runner.run("Do it", pathlib.Path("repo"), schema, edit=edit)
    return result, calls


def hooks_of(edit=None, **settings):
    """Returns the matchers a run got, by event and matcher."""
    _, [(_, options)] = run(result_message(), edit=edit, **settings)
    return {
        (event, matcher.matcher): matcher
        for event, matchers in options.hooks.items()
        for matcher in matchers
    }


def call(matcher, data):
    [callback] = matcher.hooks
    return asyncio.run(
        callback(data, data.get("tool_use_id"), {"signal": None})
    )


ORDERS = base_runner.EditScope((pathlib.Path("repo/orders"),))


def tool_use(tool, **tool_input):
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "s",
        "transcript_path": "t",
        "cwd": str(pathlib.Path("repo").resolve()),
        "tool_name": tool,
        "tool_input": tool_input,
        "tool_use_id": "t1",
    }


def denial(output):
    specific = output["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    return specific["permissionDecisionReason"]


def test_every_run_logs_its_tool_calls_without_their_inputs(caplog):
    caplog.set_level(logging.INFO)
    used = {
        **tool_use("Read", file_path="secret.py"),
        "hook_event_name": "PostToolUse",
        "tool_response": "contents",
        "duration_ms": 12,
    }

    call(hooks_of()[("PostToolUse", None)], used)

    [event] = [r for r in caplog.records if r.msg == "tool_call"]
    assert (event.tool, event.ok, event.duration_ms) == ("Read", True, 12)
    assert "secret.py" not in str(vars(event))
    assert "contents" not in str(vars(event))


def test_failed_tool_calls_are_logged_as_not_ok(caplog):
    caplog.set_level(logging.INFO)
    failed = {
        **tool_use("Edit", file_path="a.py"),
        "hook_event_name": "PostToolUseFailure",
        "error": "no match",
    }

    call(hooks_of()[("PostToolUseFailure", None)], failed)

    [event] = [r for r in caplog.records if r.msg == "tool_call"]
    assert (event.tool, event.ok) == ("Edit", False)


def test_reading_agent_gets_no_pre_tool_hooks():
    assert not [key for key in hooks_of() if key[0] == "PreToolUse"]


def test_edit_inside_the_scope_is_allowed():
    scope = hooks_of(ORDERS)[("PreToolUse", "Edit|Write")]

    assert call(scope, tool_use("Edit", file_path="orders/app.py")) == {}


@pytest.mark.parametrize(
    "path",
    [
        "web/app.py",
        "orders/../web/x.py",
        str(pathlib.Path("elsewhere/x.py").resolve()),
    ],
)
def test_edit_outside_the_scope_is_denied_with_the_reason(path):
    scope = hooks_of(ORDERS)[("PreToolUse", "Edit|Write")]

    reason = denial(call(scope, tool_use("Write", file_path=path)))

    assert "outside" in reason
    assert str(pathlib.Path("repo/orders").resolve()) in reason


def test_edit_scope_fails_closed():
    assert hooks_of(ORDERS)[("PreToolUse", "Edit|Write")].on_failure == "block"


def checked(results):
    """Returns an edit scope whose check answers `results` in turn."""
    answers = iter(results)
    calls = []

    def check(answer):
        calls.append(answer)
        return next(answers)

    return base_runner.EditScope(ORDERS.folders, check), calls


ANSWER = {"questions": [], "result": {"summary": "done"}}


def test_failing_answer_is_denied_with_the_failures():
    scope, calls = checked(["FAILED test_x"])
    answer = hooks_of(scope)[("PreToolUse", "StructuredOutput")]

    reason = denial(call(answer, tool_use("StructuredOutput", **ANSWER)))

    assert calls == [ANSWER]
    assert "FAILED test_x" in reason
    assert "check 1 of 3" in reason


def test_passing_answer_is_accepted():
    scope, _ = checked([None])
    answer = hooks_of(scope)[("PreToolUse", "StructuredOutput")]

    assert call(answer, tool_use("StructuredOutput", **ANSWER)) == {}


def test_answer_is_accepted_after_three_failed_checks():
    scope, calls = checked(["FAILED test_x"] * 3)
    answer = hooks_of(scope)[("PreToolUse", "StructuredOutput")]

    outputs = [
        call(answer, tool_use("StructuredOutput", **ANSWER)) for _ in range(4)
    ]

    assert [output == {} for output in outputs] == [False, False, False, True]
    assert len(calls) == 3


def test_answer_check_gets_the_runs_timeout():
    scope, _ = checked([])

    matchers = hooks_of(scope, timeout_minutes=20)

    assert matchers[("PreToolUse", "StructuredOutput")].timeout == 1200


def test_run_passes_prompt_model_limits_and_permissions():
    _, [(prompt, options)] = run(result_message())

    assert prompt == "Do it"
    assert options.cwd == pathlib.Path("repo").resolve()
    assert options.model == "claude-opus-5-5"
    assert options.max_turns == 10
    assert options.permission_mode == "dontAsk"
    assert options.setting_sources == ["project"]
    assert options.output_format is None


def test_run_passes_the_effort():
    _, [(_, options)] = run(result_message(), effort="xhigh")

    assert options.effort == "xhigh"


def test_effort_is_left_to_claude_code_by_default():
    _, [(_, options)] = run(result_message())

    assert options.effort is None


def test_run_blanks_api_keys_so_the_subscription_is_used():
    _, [(_, options)] = run(result_message())

    assert options.env["ANTHROPIC_API_KEY"] == ""
    assert options.env["ANTHROPIC_AUTH_TOKEN"] == ""


def test_success_returns_text_and_every_models_usage():
    result, _ = run(result_message())

    assert result.output == "done"
    assert result.error is None
    assert result.tokens_in == 152 + 33
    assert result.tokens_out == 7 + 4
    assert result.cost_usd == 0.25
    assert result.duration_ms == 1200


def test_schema_is_passed_and_structured_output_returned():
    schema = {"type": "object"}

    result, [(_, options)] = run(
        result_message(structured_output={"title": "T"}), schema=schema
    )

    assert options.output_format == {"type": "json_schema", "schema": schema}
    assert result.output == {"title": "T"}
    assert result.error is None


def test_schema_draft_declaration_is_dropped_for_claude_code():
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
    }

    _, [(_, options)] = run(result_message(structured_output={}), schema=schema)

    assert options.output_format == {
        "type": "json_schema",
        "schema": {"type": "object"},
    }


def test_missing_structured_output_is_an_error():
    result, _ = run(result_message(), schema={"type": "object"})

    assert result.error == "no output matching the schema"


def test_exhausted_structured_output_retries_is_an_error():
    result, _ = run(
        result_message(
            subtype="error_max_structured_output_retries",
            is_error=True,
            errors=["output did not match"],
        ),
        schema={"type": "object"},
    )

    assert result.error == (
        "error_max_structured_output_retries: output did not match"
    )


def test_error_result_is_returned_despite_the_exit_error():
    error_result = result_message(
        subtype="error_max_turns", is_error=True, result=None
    )

    result, _ = run(
        error_result, then_raise=claude_agent_sdk.ResultError("exit 1")
    )

    assert result.error is not None
    assert result.error.startswith("error_max_turns")


def test_failure_without_a_result_raises():
    with pytest.raises(claude_agent_sdk.CLIConnectionError):
        run(then_raise=claude_agent_sdk.CLIConnectionError("no CLI"))


def test_stream_without_a_result_raises():
    with pytest.raises(RuntimeError, match="without a result"):
        run()


def auth_status(method):
    stdout = json.dumps({"loggedIn": method != "none", "authMethod": method})
    return subprocess.CompletedProcess([], 0, stdout, "")


@pytest.mark.parametrize("method", ["claude.ai", "oauth_token"])
def test_subscription_auth_passes_for_a_subscription_login(method):
    with mock.patch.object(
        claude_code.subprocess, "run", return_value=auth_status(method)
    ) as cli:
        claude_code.check_subscription_auth()

    assert cli.call_args.kwargs["env"]["ANTHROPIC_API_KEY"] == ""
    # The SDK's bundled binary, the one the agents run on.
    assert "_bundled" in cli.call_args.args[0][0]


@pytest.mark.parametrize("method", ["api_key", "none"])
def test_subscription_auth_rejects_other_methods(method):
    with (
        mock.patch.object(
            claude_code.subprocess, "run", return_value=auth_status(method)
        ),
        pytest.raises(RuntimeError, match=method),
    ):
        claude_code.check_subscription_auth()


def test_agent_may_only_read_by_default():
    _, [(_, options)] = run(result_message())

    assert options.allowed_tools == [
        "Read(./**)",
        "Glob(./**)",
        "Grep(./**)",
        "LSP",
    ]


def test_trusted_repo_gets_the_language_servers():
    _, [(_, options)] = run(result_message())

    assert options.plugins == [
        {"type": "local", "path": str(claude_code.LSP_PLUGIN.resolve())}
    ]
    assert "test and lint commands decide" in options.system_prompt


def test_untrusted_repo_gets_no_language_servers():
    _, [(_, options)] = run(result_message(), repo_settings=False)

    assert options.plugins == []
    assert "LSP" not in options.allowed_tools
    assert options.system_prompt is None


def test_run_loads_no_plugin_from_the_host():
    _, [(_, options)] = run(result_message())

    assert options.env["CLAUDE_CODE_PLUGIN_DIRS"] == ""


def repo_map(*languages):
    return {
        "services": {
            f"s{i}": {"language": language}
            for i, language in enumerate(languages)
        }
    }


def test_missing_language_server_stops_startup(monkeypatch):
    on_path = {"pyright-langserver", "go"}
    monkeypatch.setattr(
        claude_code.shutil,
        "which",
        lambda name: name if name in on_path else None,
    )

    with pytest.raises(RuntimeError, match="go: gopls"):
        claude_code.check_language_servers(repo_map("python", "go"))


def test_gopls_also_needs_go(monkeypatch):
    monkeypatch.setattr(
        claude_code.shutil, "which", lambda name: None if name == "go" else name
    )

    with pytest.raises(RuntimeError, match="go: go"):
        claude_code.check_language_servers(repo_map("go"))


def test_language_without_a_server_is_not_checked(monkeypatch):
    monkeypatch.setattr(claude_code.shutil, "which", lambda name: None)

    claude_code.check_language_servers(repo_map("rust"))


def test_edit_and_allowed_commands_become_permission_rules():
    query, calls = fake_query(result_message())
    runner = claude_code.ClaudeCodeRunner(
        "claude-opus-5-5", 10, ["uv run pytest"]
    )
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        runner.run("Do it", pathlib.Path("repo"), edit=ORDERS)

    [(_, options)] = calls
    assert options.allowed_tools == [
        "Read(./**)",
        "Glob(./**)",
        "Grep(./**)",
        "LSP",
        "Edit(./**)",
        "Write(./**)",
        "Bash(uv run pytest)",
        "Bash(uv run pytest *)",
        "PowerShell(uv run pytest)",
        "PowerShell(uv run pytest *)",
    ]


def test_run_logs_when_the_agent_starts(caplog):
    caplog.set_level(logging.INFO)

    run(result_message())

    [event] = [r for r in caplog.records if r.msg == "agent_started"]
    assert (event.model, event.edit, event.resumed) == (
        "claude-opus-5-5",
        False,
        False,
    )


def test_runner_without_repo_settings_loads_no_settings_files():
    query, calls = fake_query(result_message())
    runner = claude_code.ClaudeCodeRunner("m", 10, repo_settings=False)

    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        runner.run("Review it", pathlib.Path("pr"))

    [(_, options)] = calls
    assert options.setting_sources == []


class FakeDatabase:
    def query(self, sql):
        if not sql.startswith("SELECT"):
            raise ValueError("send exactly one read-only statement")
        return f"rows for {sql}"


def run_with_databases(databases):
    query, calls = fake_query(result_message())
    runner = claude_code.ClaudeCodeRunner(
        "claude-opus-5-5", 10, databases=databases
    )
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        runner.run("Do it", pathlib.Path("repo"))
    return runner, calls[0][1]


def test_claude_code_offers_the_query_tool_only_with_databases():
    _, options = run_with_databases({"gold_dev": FakeDatabase()})
    _, without = run_with_databases(None)

    assert "db" in options.mcp_servers
    assert "mcp__db__query" in options.allowed_tools
    assert not without.mcp_servers
    assert "mcp__db__query" not in without.allowed_tools


@pytest.mark.parametrize(
    ("args", "text", "is_error"),
    [
        (
            {"database": "gold_dev", "sql": "SELECT 1"},
            "rows for SELECT 1",
            False,
        ),
        ({"database": "gold_dev", "sql": "DROP t"}, "read-only", True),
        (
            {"database": "prod", "sql": "SELECT 1"},
            "unknown database prod",
            True,
        ),
    ],
)
def test_query_tool_answers_or_reports_the_error(args, text, is_error):
    runner, _ = run_with_databases({"gold_dev": FakeDatabase()})

    answer = asyncio.run(runner._query(args))

    assert text in answer["content"][0]["text"]
    assert answer.get("is_error", False) is is_error


def test_claude_code_offers_the_run_tool_only_with_service_commands():
    query, calls = fake_query(result_message())
    runner = claude_code.ClaudeCodeRunner(
        "m", 10, service_commands={"orders": ["pytest"]}
    )
    with mock.patch.object(claude_code.claude_agent_sdk, "query", query):
        runner.run("Do it", pathlib.Path("repo"))
    options = calls[0][1]
    _, without = run_with_databases(None)

    assert "repo" in options.mcp_servers
    assert "mcp__repo__run" in options.allowed_tools
    assert "repo" not in without.mcp_servers


def test_run_tool_reports_a_refused_command_to_the_model(tmp_path):
    runner = claude_code.ClaudeCodeRunner(
        "m", 10, service_commands={"orders": ["pytest"]}
    )
    runner.root = tmp_path

    answer = asyncio.run(runner._run({"service": "orders", "command": "rm x"}))

    assert answer["is_error"] is True
    assert "not allowed" in answer["content"][0]["text"]
