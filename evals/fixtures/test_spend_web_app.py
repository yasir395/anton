"""Held out from the agent: graded only after the Code stage finishes."""

import api_client
from pages import orders


def test_held_out_spend_line_follows_the_header():
    assert orders.render("Ada").splitlines()[:2] == ["Orders", "Spend 17.25"]


def test_held_out_spend_covers_every_page(monkeypatch):
    monkeypatch.setattr(api_client, "PAGE_SIZE", 1)

    assert orders.render().splitlines()[1] == "Spend 42.75"
