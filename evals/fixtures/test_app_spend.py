import app


def test_total_and_spend_count_every_page(monkeypatch):
    monkeypatch.setattr(app, "PAGE_SIZE", 1)
    monkeypatch.setattr(app, "ORDERS", [{"customer": "Ada", "total": 2.5}] * 3)

    response = app.list_orders()

    assert (len(response["orders"]), response["total"]) == (1, 3)
    assert response["spend"] == 7.5
