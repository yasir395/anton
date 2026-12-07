"""Entry point: starts the poller against Linear."""

from src import config
from src import logs
from src import poller
from src import wiring
from src.agents import claude_code
from src.pipeline import orchestrator
from src.ticket_tracking import linear


def main() -> None:
    """Starts the poller against Linear."""
    logs.configure()
    settings = config.load()
    claude_code.check_subscription_auth()
    claude_code.check_language_servers(settings.repo_map)
    client = linear.LinearAPIClient(
        config={
            "LINEAR_BASE_URL": config.Config.LINEAR_BASE_URL,
            "LINEAR_API_KEY": config.Config.LINEAR_API_KEY,
            "LINEAR_USER_ID": config.Config.LINEAR_USER_ID,
            "LINEAR_TEAM_ID": config.Config.LINEAR_TEAM_ID,
        }
    )
    pipeline = orchestrator.Orchestrator(
        client,
        wiring.make_stages(settings),
        wiring.make_gates(settings),
        events_db=logs.EVENTS_DB,
    )
    poller.Poller(
        client,
        pipeline,
        settings.poll_interval,
        wiring.make_reviewer(settings, client),
    ).run()


if __name__ == "__main__":
    main()
