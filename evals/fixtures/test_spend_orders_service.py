"""Held out from the agent: graded only after the Code stage finishes."""

import app

ORDERS = [
    {"customer": "Ada", "total": 10.0},
    {"customer": "Grace", "total": 25.5},
    {"customer": "Ada", "total": 7.25},
]


def test_held_out_spend_sums_the_filtered_orders(monkeypatch):
    monkeypatch.setattr(app, "ORDERS", ORDERS)

    assert app.list_orders("Ada")["spend"] == 17.25


def test_held_out_spend_covers_every_page(monkeypatch):
    monkeypatch.setattr(app, "ORDERS", ORDERS)
    monkeypatch.setattr(app, "PAGE_SIZE", 1)

    assert app.list_orders()["spend"] == 42.75
