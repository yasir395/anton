import app


def test_list_orders_returns_every_matching_order(monkeypatch):
    monkeypatch.setattr(app, "ORDERS", [{"customer": "Ada"}] * 2)

    assert app.list_orders()["total"] == 2
