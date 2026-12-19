import pytest

import api_client


def fake_fetch(*errors):
    answers = iter(errors)

    def fetch(customer, page):
        error = next(answers, None)
        if error:
            raise error
        return {"orders": [], "total": 0}

    return fetch


def test_a_deploy_is_waited_out(monkeypatch):
    monkeypatch.setattr(
        api_client,
        "_fetch",
        fake_fetch(api_client.ApiError(503), api_client.ApiError(502)),
    )
    monkeypatch.setattr(api_client, "FIRST_DELAY_SECONDS", 0)

    assert api_client.get_orders() == {"orders": [], "total": 0}


def test_a_client_error_is_not_retried(monkeypatch):
    monkeypatch.setattr(
        api_client, "_fetch", fake_fetch(api_client.ApiError(400))
    )

    with pytest.raises(api_client.ApiError):
        api_client.get_orders()
