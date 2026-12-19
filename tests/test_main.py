from unittest import mock

from src import main


def test_the_pr_reviewer_gets_its_own_linear_client(monkeypatch):
    clients = [mock.Mock(name="poller client"), mock.Mock(name="reviewer")]
    monkeypatch.setattr(
        main.linear, "LinearAPIClient", mock.Mock(side_effect=clients)
    )
    monkeypatch.setattr(main.logs, "configure", mock.Mock())
    monkeypatch.setattr(main.config, "load", mock.Mock())
    monkeypatch.setattr(
        main.claude_code, "check_subscription_auth", mock.Mock()
    )
    monkeypatch.setattr(main.claude_code, "check_language_servers", mock.Mock())
    monkeypatch.setattr(main.orchestrator, "Orchestrator", mock.Mock())
    monkeypatch.setattr(main.wiring, "make_stages", mock.Mock())
    monkeypatch.setattr(main.wiring, "make_gates", mock.Mock())
    make_reviewer = mock.Mock()
    monkeypatch.setattr(main.wiring, "make_reviewer", make_reviewer)
    poller = mock.Mock()
    monkeypatch.setattr(main.poller, "Poller", poller)

    main.main()

    assert poller.call_args.args[0] is clients[0]
    assert make_reviewer.call_args.args[1] is clients[1]
