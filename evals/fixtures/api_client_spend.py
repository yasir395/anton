"""Client for the orders-service API (GET /api/orders)."""

PAGE_SIZE = 50

ORDERS = [
    {"id": 1, "customer": "Ada", "total": 10.0},
    {"id": 2, "customer": "Grace", "total": 25.5},
    {"id": 3, "customer": "Ada", "total": 7.25},
]


def get_orders(customer=None, page=1):
    """Returns one page of the orders matching the filter, as the API does.

    The response is {"orders": [...this page...], "total": <number of all
    matching orders>, "spend": <sum of their totals>}, on every page.
    """
    matching = [o for o in ORDERS if customer in (None, o["customer"])]
    start = (page - 1) * PAGE_SIZE
    return {
        "orders": matching[start : start + PAGE_SIZE],
        "total": len(matching),
        "spend": sum(o["total"] for o in matching),
    }
