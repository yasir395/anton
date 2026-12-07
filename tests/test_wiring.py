import dataclasses
import os
import pathlib
from unittest import mock

import pytest

from src import config
from src import databases
from src import wiring
from src.agents import claude_code
from src.pipeline import routing
from src.ticket_tracking import schema


def test_make_runner_uses_the_agent_sdk():
    agent = config.AgentSettings("claude-opus-5-5", 10, ("uv run pytest",))

    runner = wiring.make_runner(agent)

    assert isinstance(runner, claude_code.ClaudeCodeRunner)
    assert runner.model == "claude-opus-5-5"
    assert runner.allowed_commands == ("uv run pytest",)


def test_make_runner_passes_the_agent_timeout():
    agent = config.AgentSettings("m", 10, timeout_minutes=5)

    assert wiring.make_runner(agent).timeout_minutes == 5


def test_make_runner_passes_the_agent_effort():
    agent = config.AgentSettings("m", 10, effort="xhigh")

    assert wiring.make_runner(agent).effort == "xhigh"


def test_roles_inherit_their_agents_effort():
    agent = config.AgentSettings(
        "m", 10, roles={"conventions": "s"}, effort="xhigh"
    )

    assert wiring.make_roles(agent)["conventions"].effort == "xhigh"


def make_settings(senior_agent_gate, human_gate=False):
    agent = config.AgentSettings("claude-opus-5-5", 10)
    return config.Settings(
        poll_interval=60,
        senior_agent_gate=senior_agent_gate,
        human_gate=human_gate,
        agents={"senior_agent": agent},
        repo_map={},
        repos_dir=pathlib.Path("repos"),
        repo_map_path=pathlib.Path("repo-map.yaml"),
        github_org="acme",
    )


def test_make_gates_puts_the_senior_agent_before_the_human():
    settings = make_settings(senior_agent_gate=True, human_gate=True)

    gates = wiring.make_gates(settings)

    assert [(gate.name, gate.enabled) for gate in gates] == [
        ("senior_agent", True),
        ("human", True),
    ]


def test_make_gates_leaves_out_a_disabled_senior_agent_gate():
    gates = wiring.make_gates(make_settings(senior_agent_gate=False))

    assert [gate.name for gate in gates] == ["human"]


def test_make_gates_keeps_a_disabled_human_gate_for_new_services():
    gates = wiring.make_gates(make_settings(senior_agent_gate=False))

    assert not gates[0].enabled
    assert gates[0].human


def test_make_stages_builds_every_stage_from_the_repo_config():
    stages = wiring.make_stages(config.load())

    assert list(stages) == routing.PIPELINE
    assert all(stages[stage].name == stage for stage in stages)


def test_developer_may_run_each_services_commands():
    settings = config.load()

    developer = wiring.make_stages(settings)[schema.Stage.CODE].runner

    assert "uv run pytest" in developer.service_commands["reports-service"]


def test_service_commands_include_each_services_dev_commands():
    repo_map = {
        "services": {
            "api": {
                "test_command": "go test ./...",
                "lint_command": "golangci-lint run",
                "dev_commands": ["go vet", "gofmt"],
            },
            "web": {"test_command": "npm test"},
        }
    }

    assert wiring.service_commands(repo_map, ("git log",)) == {
        "api": [
            "go test ./...",
            "golangci-lint run",
            "go vet",
            "gofmt",
            "git log",
        ],
        "web": ["npm test", "git log"],
    }


def test_developer_may_run_each_services_dev_commands():
    settings = config.load()

    developer = wiring.make_stages(settings)[schema.Stage.CODE].runner

    assert "go test" in developer.service_commands["ps-analytics-backend"]


def test_rca_may_run_git_history_in_each_service():
    stages = wiring.make_stages(config.load())

    commands = stages[schema.Stage.RCA].runner.service_commands
    assert "git log" in commands["ps-analytics-backend"]


def test_make_stages_gives_code_a_runner_per_tier():
    stages = wiring.make_stages(config.load())

    tiers = stages[schema.Stage.CODE].tiers
    assert {level: runner.model for level, runner in tiers.items()} == (
        config.load().agents["code"].tiers
    )


def test_code_gets_a_simplifier_that_may_run_the_services_commands():
    settings = config.load()

    simplifier = wiring.make_stages(settings)[schema.Stage.CODE].simplifier

    assert simplifier.model == settings.agents["simplify"].model
    assert simplifier.service_commands == wiring.service_commands(
        settings.repo_map, settings.agents["code"].allowed_commands
    )


def test_make_stages_gives_review_a_runner_per_role():
    stages = wiring.make_stages(config.load())

    roles = stages[schema.Stage.REVIEW].panel.roles
    assert {role: runner.model for role, runner in roles.items()} == (
        config.load().agents["review"].roles
    )


def test_pr_review_roles_load_no_settings_from_the_pull_request():
    settings = config.load()
    settings.agents["pr_review"] = config.AgentSettings(
        "m", 5, roles={"triage": "claude-haiku-5-5"}
    )

    reviewer = wiring.make_reviewer(settings, mock.Mock())

    assert reviewer is not None
    assert reviewer.triage.repo_settings is False


def test_make_reviewer_follows_the_pr_review_agent_in_config():
    client = mock.Mock()

    reviewer = wiring.make_reviewer(config.load(), client)

    assert reviewer is not None
    assert reviewer.tracker is client


def test_pr_review_loads_no_settings_from_the_pull_request():
    settings = config.load()
    settings.agents["pr_review"] = config.AgentSettings("m", 5)

    reviewer = wiring.make_reviewer(settings, mock.Mock())

    assert reviewer is not None
    assert reviewer.runner.repo_settings is False


def test_make_reviewer_is_off_without_its_agent():
    assert wiring.make_reviewer(make_settings(False), mock.Mock()) is None


def with_databases(monkeypatch, agent_databases=("gold_dev",)):
    monkeypatch.setenv("RCA_GOLD_DEV_DB_URL", "postgresql://u:s3cret@h/db")
    settings = config.load()
    db = config.DatabaseSettings("RCA_GOLD_DEV_DB_URL", "dev gold")
    agent = dataclasses.replace(
        settings.agents["orientation"], databases=agent_databases
    )
    return dataclasses.replace(
        settings,
        databases={"gold_dev": db, "silver_dev": db},
        agents={**settings.agents, "orientation": agent},
    )


def test_make_databases_checks_only_the_ones_agents_use(monkeypatch):
    checked = []
    monkeypatch.setattr(
        databases.ReadOnlyDatabase,
        "check",
        lambda self: checked.append(self.name),
    )

    found = wiring.make_databases(with_databases(monkeypatch))

    assert list(found) == ["gold_dev"]
    assert checked == ["gold_dev"]


def test_a_writable_database_stops_the_pipeline_at_startup(monkeypatch):
    def refuse(self):
        raise RuntimeError("database gold_dev's role can write")

    monkeypatch.setattr(databases.ReadOnlyDatabase, "check", refuse)

    with pytest.raises(RuntimeError, match="can write"):
        wiring.make_stages(with_databases(monkeypatch))


def test_make_runner_gives_an_agent_only_its_own_databases():
    agent = config.AgentSettings("m", 5, databases=("gold_dev",))
    gold = databases.ReadOnlyDatabase("gold_dev", "url")
    silver = databases.ReadOnlyDatabase("silver_dev", "url")

    runner = wiring.make_runner(
        agent, databases={"gold_dev": gold, "silver_dev": silver}
    )

    assert runner.databases == {"gold_dev": gold}


def test_database_urls_leave_the_environment_agents_inherit(monkeypatch):
    monkeypatch.setattr(databases.ReadOnlyDatabase, "check", lambda self: None)

    found = wiring.make_databases(with_databases(monkeypatch))

    assert "RCA_GOLD_DEV_DB_URL" not in os.environ
    assert found["gold_dev"].name == "gold_dev"
