from pages import orders


def test_count_line_follows_the_header():
    assert orders.render().splitlines()[:2] == ["Orders", "Showing 3 orders"]


def test_count_follows_the_filter():
    assert orders.render("Ada").splitlines()[1] == "Showing 2 orders"
