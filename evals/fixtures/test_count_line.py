import api_client
from pages import orders


def test_count_line_follows_the_header():
    assert orders.render().splitlines()[:2] == ["Orders", "Showing 3 orders"]


def test_count_follows_the_filter():
    assert orders.render("Ada").splitlines()[1] == "Showing 2 orders"


def test_count_covers_every_page(monkeypatch):
    monkeypatch.setattr(api_client, "PAGE_SIZE", 1)

    assert orders.render().splitlines()[1:] == ["Showing 3 orders", "#1 Ada 10.00"]


def test_count_line_shows_zero_when_nothing_matches():
    assert orders.render("Nobody").splitlines() == ["Orders", "Showing 0 orders"]
