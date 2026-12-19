"""Settings from the environment (.env) and from config.toml."""

import dataclasses
import os
import pathlib
import tomllib

import dotenv
import yaml

from src.agents import base_runner
from validation import contract

dotenv.load_dotenv()

CONFIG_PATH = pathlib.Path(__file__).parent.parent / "config.toml"
REPO_MAP = contract.Contract("repo-map-schema.json")
COMPLEXITIES = ("low", "medium", "high")
# Claude Code's effort levels; an agent without one gets its model's default.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The review agents that may run on their own model (findings.Panel):
# the convention reviewers and their checks, the PR reviewer's triage,
# and the grouping of duplicate findings.
ROLES = ("conventions", "triage", "dedupe")
# The agents that may query [databases]: gathering evidence is RCA's job.
DATABASE_AGENTS = ("rca",)


class Config:
    """Linear connection settings."""

    LINEAR_BASE_URL = os.getenv("LINEAR_BASE_URL", "")
    LINEAR_API_KEY = os.getenv("LINEAR_API_KEY", "")
    LINEAR_USER_ID = os.getenv("LINEAR_USER_ID", "")
    LINEAR_TEAM_ID = os.getenv("LINEAR_TEAM_ID", "")


@dataclasses.dataclass(frozen=True)
class AgentSettings:
    """The Claude Code model and limits one agent runs on."""

    model: str
    max_turns: int
    allowed_commands: tuple[str, ...] = ()
    # A cheaper model per change-plan complexity; others run on `model`.
    tiers: dict[str, str] = dataclasses.field(default_factory=dict)
    # A model per review role (`ROLES`); other review agents run on `model`.
    roles: dict[str, str] = dataclasses.field(default_factory=dict)
    timeout_minutes: int = base_runner.TIMEOUT_MINUTES
    # The [databases] it may query, read-only.
    databases: tuple[str, ...] = ()
    # One of `EFFORTS`, for its tiers and roles too.
    effort: str | None = None


@dataclasses.dataclass(frozen=True)
class DatabaseSettings:
    """A database agents may query read-only (src/databases.py).

    Attributes:
        env: The environment variable holding its connection URL; the URL
            itself never enters config, prompts or logs.
        description: What it holds, shown to the agents that may query it.
    """

    env: str
    description: str


@dataclasses.dataclass(frozen=True)
class RetrievalSettings:
    """Code search before Orientation and Code (src/retrieval.py)."""

    enabled: bool = True
    top_k: int = 8


@dataclasses.dataclass(frozen=True)
class Settings:
    """Orchestrator settings from config.toml."""

    poll_interval: int
    senior_agent_gate: bool
    human_gate: bool
    agents: dict[str, AgentSettings]
    repo_map: dict
    repos_dir: pathlib.Path
    repo_map_path: pathlib.Path
    github_org: str
    retrieval: RetrievalSettings = dataclasses.field(
        default_factory=RetrievalSettings
    )
    databases: dict[str, DatabaseSettings] = dataclasses.field(
        default_factory=dict
    )


def _positive_int(value: object, name: str) -> int:
    # bool is an int subclass, so `true` would otherwise pass as 1.
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive whole number")
    return value


def _gate_enabled(data: dict, gate: str) -> bool:
    enabled = data["gates"][gate]["enabled"]
    # A quoted "false" would read as truthy and silently leave the gate on.
    if not isinstance(enabled, bool):
        raise ValueError(f"gates.{gate}.enabled must be true or false")
    return enabled


def _strings(data: dict, key: str, name: str) -> tuple[str, ...]:
    values = data.get(key, [])
    if not isinstance(values, list) or not all(
        isinstance(value, str) and value for value in values
    ):
        raise ValueError(f"{name}.{key} must list names")
    return tuple(values)


def _agent(name: str, data: dict) -> AgentSettings:
    if "provider" in data:
        raise ValueError(
            f"agents.{name}.provider: every agent runs on Claude Code"
            " (Step 15); remove the line"
        )
    if not isinstance(data["model"], str) or not data["model"]:
        raise ValueError(f"agents.{name}.model must be a model name")
    commands = data.get("allowed_commands", [])
    if not isinstance(commands, list) or not all(
        isinstance(command, str) and command for command in commands
    ):
        raise ValueError(f"agents.{name}.allowed_commands must list commands")
    databases = _strings(data, "databases", f"agents.{name}")
    if "effort" in data and data["effort"] not in EFFORTS:
        raise ValueError(f"agents.{name}.effort must be one of {list(EFFORTS)}")
    tiers = data.get("tiers", {})
    if not isinstance(tiers, dict) or not all(
        level in COMPLEXITIES and isinstance(model, str) and model
        for level, model in tiers.items()
    ):
        raise ValueError(
            f"agents.{name}.tiers must map {list(COMPLEXITIES)} to models"
        )
    roles = data.get("roles", {})
    if not isinstance(roles, dict) or not all(
        role in ROLES and isinstance(model, str) and model
        for role, model in roles.items()
    ):
        raise ValueError(
            f"agents.{name}.roles must map {list(ROLES)} to models"
        )
    return AgentSettings(
        model=data["model"],
        max_turns=_positive_int(data["max_turns"], f"agents.{name}.max_turns"),
        allowed_commands=tuple(commands),
        tiers=tiers,
        roles=roles,
        timeout_minutes=_positive_int(
            data.get("timeout_minutes", base_runner.TIMEOUT_MINUTES),
            f"agents.{name}.timeout_minutes",
        ),
        databases=databases,
        effort=data.get("effort"),
    )


def _repo_map(path: pathlib.Path) -> dict:
    with path.open(encoding="utf-8") as file:
        repo_map = yaml.safe_load(file)
    errors = REPO_MAP.validate(repo_map)
    if errors:
        raise ValueError(f"{path.name} is invalid: " + "; ".join(errors))
    return repo_map


def _databases(
    data: dict, agents: dict[str, AgentSettings]
) -> dict[str, DatabaseSettings]:
    databases = {}
    for name, section in data.get("databases", {}).items():
        env, description = section["env"], section["description"]
        if not isinstance(env, str) or not isinstance(description, str):
            raise ValueError(f"databases.{name} needs env and description")
        # Only the variable is named: its value is a URL with a password.
        if not os.getenv(env):
            raise ValueError(f"databases.{name} needs {env} in the environment")
        databases[name] = DatabaseSettings(env, description)
    for agent_name, agent in agents.items():
        if agent.databases and agent_name not in DATABASE_AGENTS:
            raise ValueError(
                f"agents.{agent_name} may not query databases; only"
                f" {list(DATABASE_AGENTS)} may"
            )
        unknown = set(agent.databases) - set(databases)
        if unknown:
            raise ValueError(
                f"agents.{agent_name}.databases names {sorted(unknown)},"
                " which [databases] does not configure"
            )
    return databases


def _retrieval(data: dict) -> RetrievalSettings:
    section = data.get("retrieval", {})
    settings = RetrievalSettings(
        enabled=section.get("enabled", True),
        top_k=_positive_int(section.get("top_k", 8), "retrieval.top_k"),
    )
    if not isinstance(settings.enabled, bool):
        raise ValueError("retrieval.enabled must be true or false")
    return settings


def load(path: pathlib.Path = CONFIG_PATH) -> Settings:
    """Reads the settings from `path`.

    Raises:
        KeyError: A setting is missing.
        ValueError: A setting has the wrong type or value, an agent names
            a provider, a database's URL variable is unset, or the repo
            map breaks
            validation/repo-map-schema.json.
    """
    with path.open("rb") as file:
        data = tomllib.load(file)
    agents = {
        name: _agent(name, agent) for name, agent in data["agents"].items()
    }
    return Settings(
        poll_interval=_positive_int(data["poll_interval"], "poll_interval"),
        senior_agent_gate=_gate_enabled(data, "senior_agent"),
        human_gate=_gate_enabled(data, "human"),
        agents=agents,
        repo_map=_repo_map(path.parent / data["repo_map"]),
        repos_dir=path.parent / data["repos_dir"],
        repo_map_path=path.parent / data["repo_map"],
        github_org=data["github_org"],
        retrieval=_retrieval(data),
        databases=_databases(data, agents),
    )
