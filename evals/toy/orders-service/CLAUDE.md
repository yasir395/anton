# orders-service

Owns orders and the orders API. `GET /api/orders?customer=&page=` returns one
page of matching orders and `total`, the count of every matching order across
pages. Handlers live in `app.py`; tests in `tests/`, run with pytest.
