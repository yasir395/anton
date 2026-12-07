import app


def test_total_counts_every_page(monkeypatch):
    monkeypatch.setattr(app, "PAGE_SIZE", 1)
    monkeypatch.setattr(app, "ORDERS", [{"customer": "Ada"}] * 3)

    response = app.list_orders()

    assert (len(response["orders"]), response["total"]) == (1, 3)
