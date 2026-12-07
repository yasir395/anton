"""Builds the pipeline's runners, stages, gates and reviewer from config."""

import dataclasses
import os

from src import config
from src import databases
from src import pr_review
from src import repos
from src import retrieval
from src.agents import base_runner
from src.agents import claude_code
from src.pipeline import base_gate
from src.pipeline import base_stage
from src.pipeline.gates import human
from src.pipeline.gates import senior_agent
from src.pipeline.stages import code
from src.pipeline.stages import design
from src.pipeline.stages import integration_test
from src.pipeline.stages import knowledge_update
from src.pipeline.stages import merge
from src.pipeline.stages import orientation
from src.pipeline.stages import pull_request
from src.pipeline.stages import rca
from src.pipeline.stages import review
from src.ticket_tracking import base_client
from src.ticket_tracking import schema


def make_runner(
    agent: config.AgentSettings,
    repo_settings: bool = True,
    databases: dict[str, databases.ReadOnlyDatabase] | None = None,
    service_commands: dict[str, list[str]] | None = None,
) -> base_runner.AgentRunner:
    """Returns the Claude Code runner for `agent`.

    Args:
        agent: The agent's settings from config.toml.
        repo_settings: Claude Code loads the checkout's .claude/settings.
        databases: Every checked database; the agent gets only the ones
            its settings name.
        service_commands: What the agent may run from each service's
            folder, through the pipeline's run tool.
    """
    return claude_code.ClaudeCodeRunner(
        agent.model,
        agent.max_turns,
        agent.allowed_commands,
        agent.timeout_minutes,
        repo_settings,
        databases={name: (databases or {})[name] for name in agent.databases},
        service_commands=service_commands,
        effort=agent.effort,
    )


def make_roles(
    agent: config.AgentSettings, repo_settings: bool = True
) -> dict[str, base_runner.AgentRunner]:
    """Returns a runner for each review role `agent` gives its own model."""
    return {
        role: make_runner(
            dataclasses.replace(agent, model=model), repo_settings
        )
        for role, model in agent.roles.items()
    }


def make_databases(
    settings: config.Settings,
) -> dict[str, databases.ReadOnlyDatabase]:
    """Returns each database an agent uses, checked to be read-only.

    Every configured URL then leaves the environment: agents, their shell
    commands and the test suites inherit it, and could print it or connect
    around the read-only query tool.

    Raises:
        RuntimeError: One cannot be reached, or its role can write.
    """
    used = {
        name for agent in settings.agents.values() for name in agent.databases
    }
    found = {}
    for name, database in settings.databases.items():
        url = os.environ.pop(database.env, "")
        if name in used:
            found[name] = databases.ReadOnlyDatabase(name, url)
            found[name].check()
    return found


def service_commands(
    repo_map: dict, extra: tuple[str, ...] = ()
) -> dict[str, list[str]]:
    """Returns what an agent may run from each service's folder.

    That is the service's test, lint and dev commands from the repo map,
    then `extra` (the agent's own allowed commands, e.g. git log).
    """
    return {
        name: [
            *(
                service[key]
                for key in ("test_command", "lint_command")
                if key in service
            ),
            *service.get("dev_commands", []),
            *extra,
        ]
        for name, service in repo_map["services"].items()
    }


def make_stages(
    settings: config.Settings,
) -> dict[schema.Stage, base_stage.BaseStage]:
    """Returns every stage, each on its agent from config.toml.

    The Developer (Code) and RCA may also run, from each service's folder,
    its test_command, lint_command and dev_commands from the repo map, and
    their own allowed commands (e.g. git log).
    """
    checked = make_databases(settings)
    agents = {
        name: make_runner(agent, databases=checked)
        for name, agent in settings.agents.items()
    }
    developer = settings.agents["code"]
    architect = settings.agents["rca"]
    in_services = {
        name: service_commands(settings.repo_map, agent.allowed_commands)
        for name, agent in (("code", developer), ("rca", architect))
    }
    code_tiers = {
        level: make_runner(
            dataclasses.replace(developer, model=model),
            service_commands=in_services["code"],
        )
        for level, model in developer.tiers.items()
    }
    clones = repos.Repos(settings.repos_dir, settings.repo_map)
    finder = (
        retrieval.Finder(
            settings.repos_dir.parent / "index",
            settings.retrieval.top_k,
        )
        if settings.retrieval.enabled
        else None
    )
    return {
        schema.Stage.DESIGN: design.DesignStage(agents["design"], clones),
        schema.Stage.RCA: rca.RCAStage(
            make_runner(
                architect,
                databases=checked,
                service_commands=in_services["rca"],
            ),
            clones,
            {
                name: settings.databases[name].description
                for name in architect.databases
            },
        ),
        schema.Stage.ORIENTATION: orientation.OrientationStage(
            agents["orientation"], clones, finder
        ),
        schema.Stage.CODE: code.CodeStage(
            make_runner(developer, service_commands=in_services["code"]),
            clones,
            code_tiers,
            finder,
            simplifier=make_runner(
                settings.agents["simplify"],
                service_commands=in_services["code"],
            ),
        ),
        schema.Stage.REVIEW: review.ReviewStage(
            agents["review"], clones, make_roles(settings.agents["review"])
        ),
        schema.Stage.KNOWLEDGE_UPDATE: knowledge_update.KnowledgeUpdateStage(
            agents["knowledge_update"], clones, settings.repo_map_path
        ),
        schema.Stage.INTEGRATION_TEST: integration_test.IntegrationTestStage(
            clones
        ),
        schema.Stage.PULL_REQUEST: pull_request.PullRequestStage(clones),
        schema.Stage.MERGE: merge.MergeStage(clones, agents["review"]),
    }


def make_gates(settings: config.Settings) -> list[base_gate.Gate]:
    """Returns the gates in review order.

    A disabled senior gate is left out. The human gate is always built,
    disabled per config, because a new-service design forces it on.
    """
    gates: list[base_gate.Gate] = []
    if settings.senior_agent_gate:
        runner = make_runner(settings.agents["senior_agent"])
        gates.append(senior_agent.SeniorAgentGate(runner, settings.repos_dir))
    gates.append(human.HumanGate(enabled=settings.human_gate))
    return gates


def make_reviewer(
    settings: config.Settings, client: base_client.IssueTrackerClient
) -> pr_review.PRReviewer | None:
    """Returns the pull request reviewer if config.toml has its agent."""
    agent = settings.agents.get("pr_review")
    if agent is None:
        return None
    return pr_review.PRReviewer(
        # A pull request's own .claude/settings.json could add hooks or
        # permissions, so its checkout's settings are not loaded.
        make_runner(agent, repo_settings=False),
        client,
        settings.repos_dir / ".reviews",
        settings.github_org,
        make_roles(agent, repo_settings=False),
    )
