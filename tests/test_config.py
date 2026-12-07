import pytest

from src import config

VALID = """
poll_interval = 30
repo_map = "repo-map.yaml"
repos_dir = "repos"
github_org = "acme"

[gates.senior_agent]
enabled = true

[gates.human]
enabled = false

[agents.spec]
model = "claude-opus-5-5"
max_turns = 10
"""


REPO_MAP = """
services:
  orders-service:
    repo: git@github.com:example/orders-service.git
    responsibility: Orders
    owns: [orders]
"""


def write(tmp_path, text, repo_map=REPO_MAP):
    (tmp_path / "repo-map.yaml").write_text(repo_map)
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_load_reads_every_setting(tmp_path):
    settings = config.load(write(tmp_path, VALID))

    assert settings == config.Settings(
        poll_interval=30,
        senior_agent_gate=True,
        human_gate=False,
        agents={"spec": config.AgentSettings("claude-opus-5-5", 10)},
        repo_map={
            "services": {
                "orders-service": {
                    "repo": "git@github.com:example/orders-service.git",
                    "responsibility": "Orders",
                    "owns": ["orders"],
                }
            }
        },
        repos_dir=tmp_path / "repos",
        repo_map_path=tmp_path / "repo-map.yaml",
        github_org="acme",
    )


def test_repo_config_loads():
    config.load()


def test_quoted_gate_flag_is_rejected(tmp_path):
    text = VALID.replace("enabled = false", 'enabled = "false"')

    with pytest.raises(ValueError, match="gates.human.enabled"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize("interval", ["0", "-5", "1.5", '"60"', "true"])
def test_bad_poll_interval_is_rejected(tmp_path, interval):
    text = VALID.replace("poll_interval = 30", f"poll_interval = {interval}")

    with pytest.raises(ValueError, match="poll_interval"):
        config.load(write(tmp_path, text))


def test_missing_gate_is_rejected(tmp_path):
    text = VALID.replace("[gates.human]\nenabled = false\n", "")

    with pytest.raises(KeyError, match="human"):
        config.load(write(tmp_path, text))


def test_agent_naming_a_provider_is_rejected(tmp_path):
    text = VALID + 'provider = "openai"\n'

    with pytest.raises(ValueError, match="agents.spec.provider") as info:
        config.load(write(tmp_path, text))

    assert "every agent runs on Claude Code" in str(info.value)


def test_bad_max_turns_is_rejected(tmp_path):
    text = VALID.replace("max_turns = 10", "max_turns = 0")

    with pytest.raises(ValueError, match="agents.spec.max_turns"):
        config.load(write(tmp_path, text))


def test_agent_timeout_defaults_and_can_be_set(tmp_path):
    default = config.load(write(tmp_path, VALID)).agents["spec"]
    text = VALID + "timeout_minutes = 20\n"
    custom = config.load(write(tmp_path, text)).agents["spec"]

    assert (default.timeout_minutes, custom.timeout_minutes) == (60, 20)


def test_agent_effort_defaults_to_none_and_can_be_set(tmp_path):
    default = config.load(write(tmp_path, VALID)).agents["spec"]
    text = VALID + 'effort = "xhigh"\n'
    custom = config.load(write(tmp_path, text)).agents["spec"]

    assert (default.effort, custom.effort) == (None, "xhigh")


@pytest.mark.parametrize("value", ['"huge"', "3", "true"])
def test_bad_agent_effort_is_rejected(tmp_path, value):
    text = VALID + f"effort = {value}\n"

    with pytest.raises(ValueError, match="agents.spec.effort"):
        config.load(write(tmp_path, text))


def test_bad_agent_timeout_is_rejected(tmp_path):
    text = VALID + "timeout_minutes = 0\n"

    with pytest.raises(ValueError, match="agents.spec.timeout_minutes"):
        config.load(write(tmp_path, text))


def test_agent_reads_allowed_commands(tmp_path):
    text = VALID + 'allowed_commands = ["uv run pytest"]\n'

    settings = config.load(write(tmp_path, text))

    assert settings.agents["spec"].allowed_commands == ("uv run pytest",)


def test_agent_reads_its_model_tiers(tmp_path):
    text = VALID + 'tiers = { low = "claude-haiku-5-5" }\n'

    settings = config.load(write(tmp_path, text))

    assert settings.agents["spec"].tiers == {"low": "claude-haiku-5-5"}


@pytest.mark.parametrize(
    "tiers", ['{ trivial = "claude-haiku-5-5" }', '{ low = "" }', '"low"']
)
def test_bad_model_tiers_are_rejected(tmp_path, tiers):
    with pytest.raises(ValueError, match="tiers"):
        config.load(write(tmp_path, VALID + f"tiers = {tiers}\n"))


def test_agent_reads_its_review_role_models(tmp_path):
    text = VALID + 'roles = { conventions = "claude-sonnet-5-5" }\n'

    settings = config.load(write(tmp_path, text))

    assert settings.agents["spec"].roles == {"conventions": "claude-sonnet-5-5"}


@pytest.mark.parametrize(
    "roles", ['{ bugs = "claude-haiku-5-5" }', '{ triage = "" }', '"triage"']
)
def test_bad_review_roles_are_rejected(tmp_path, roles):
    with pytest.raises(ValueError, match="roles"):
        config.load(write(tmp_path, VALID + f"roles = {roles}\n"))


def test_allowed_commands_must_be_a_list_of_commands(tmp_path):
    text = VALID + 'allowed_commands = "uv run pytest"\n'

    with pytest.raises(ValueError, match="allowed_commands"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize(
    ("repo_map", "error"),
    [
        ("services: {}", "services: {} should be non-empty"),
        (
            "services: {orders: {repo: x, owns: [orders]}}",
            "'responsibility' is a required property",
        ),
        (
            "services: {Orders: {repo: x, responsibility: y, owns: [orders]}}",
            "'Orders' does not match",
        ),
        (
            "services: {orders: {repo: x, responsibility: y, owns: [o],"
            " dev_commands: go test}}",
            "'go test' is not of type 'array'",
        ),
    ],
)
def test_invalid_repo_map_is_rejected(tmp_path, repo_map, error):
    with pytest.raises(ValueError, match="repo-map.yaml is invalid") as info:
        config.load(write(tmp_path, VALID, repo_map))

    assert error in str(info.value)


def test_retrieval_defaults_when_the_section_is_missing(tmp_path):
    settings = config.load(write(tmp_path, VALID))

    assert settings.retrieval == config.RetrievalSettings()


def test_retrieval_section_is_read(tmp_path):
    text = VALID + "\n[retrieval]\nenabled = false\ntop_k = 3\n"

    settings = config.load(write(tmp_path, text))

    assert settings.retrieval == config.RetrievalSettings(
        enabled=False, top_k=3
    )


def test_bad_retrieval_top_k_is_rejected(tmp_path):
    text = VALID + "\n[retrieval]\ntop_k = 0\n"

    with pytest.raises(ValueError, match="retrieval.top_k"):
        config.load(write(tmp_path, text))


RCA = """
[agents.rca]
model = "claude-opus-5-5"
max_turns = 10
"""

GOLD = """
[databases.gold_dev]
env = "RCA_GOLD_DEV_DB_URL"
description = "dev gold layer"
"""


def test_databases_are_read_by_their_url_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("RCA_GOLD_DEV_DB_URL", "postgresql://u:s3cret@h/db")
    text = VALID + RCA + 'databases = ["gold_dev"]\n' + GOLD

    settings = config.load(write(tmp_path, text))

    assert settings.databases == {
        "gold_dev": config.DatabaseSettings(
            "RCA_GOLD_DEV_DB_URL", "dev gold layer"
        )
    }
    assert settings.agents["rca"].databases == ("gold_dev",)


def test_database_needs_its_url_variable_in_the_environment(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("RCA_GOLD_DEV_DB_URL", raising=False)

    with pytest.raises(ValueError, match="RCA_GOLD_DEV_DB_URL") as info:
        config.load(write(tmp_path, VALID + GOLD))

    assert "postgresql" not in str(info.value)


def test_agent_databases_must_be_configured_databases(tmp_path):
    text = VALID + RCA + 'databases = ["gold_dev"]\n'

    with pytest.raises(ValueError, match="agents.rca.databases"):
        config.load(write(tmp_path, text))


def test_only_the_rca_agent_may_query_databases(tmp_path, monkeypatch):
    monkeypatch.setenv("RCA_GOLD_DEV_DB_URL", "postgresql://u:s3cret@h/db")
    text = VALID + 'databases = ["gold_dev"]\n' + GOLD

    with pytest.raises(ValueError, match="agents.spec may not query"):
        config.load(write(tmp_path, text))


def test_no_databases_section_means_none(tmp_path):
    settings = config.load(write(tmp_path, VALID))

    assert settings.databases == {}
    assert settings.agents["spec"].databases == ()
