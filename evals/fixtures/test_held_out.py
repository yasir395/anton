"""Held out from the agent: graded only after the Code stage finishes."""

import api_client
from pages import orders


def test_held_out_count_line_follows_the_header():
    assert orders.render().splitlines()[:2] == ["Orders", "Showing 3 orders"]


def test_held_out_count_follows_the_filter():
    assert orders.render("Ada").splitlines()[1] == "Showing 2 orders"


def test_held_out_count_covers_every_page(monkeypatch):
    monkeypatch.setattr(api_client, "PAGE_SIZE", 1)

    lines = orders.render().splitlines()

    assert lines[1] == "Showing 3 orders"
    assert len(lines) == 3
