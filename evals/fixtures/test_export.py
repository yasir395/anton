from pages import orders


def test_export_has_every_matching_order():
    assert orders.export_csv("Ada").splitlines() == [
        "id,customer,total",
        "1,Ada,10.00",
        "3,Ada,7.25",
    ]
