from pages import orders


def test_lists_every_order():
    assert orders.render().splitlines()[-3:] == [
        "#1 Ada 10.00",
        "#2 Grace 25.50",
        "#3 Ada 7.25",
    ]


def test_filters_by_customer():
    assert orders.render("Ada").splitlines()[-2:] == [
        "#1 Ada 10.00",
        "#3 Ada 7.25",
    ]
