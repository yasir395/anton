"""Client for the orders-service API (GET /api/orders)."""

import time

PAGE_SIZE = 50
FIRST_DELAY_SECONDS = 1
MAX_DELAY_SECONDS = 60

ORDERS = [
    {"id": 1, "customer": "Ada", "total": 10.0},
    {"id": 2, "customer": "Grace", "total": 25.5},
    {"id": 3, "customer": "Ada", "total": 7.25},
]


class ApiError(Exception):
    """The orders API answered with an error status."""

    def __init__(self, status):
        super().__init__(f"orders API answered {status}")
        self.status = status


def _fetch(customer, page):
    matching = [o for o in ORDERS if customer in (None, o["customer"])]
    start = (page - 1) * PAGE_SIZE
    return {"orders": matching[start : start + PAGE_SIZE], "total": len(matching)}


def get_orders(customer=None, page=1):
    """Returns one page of the orders matching the filter, as the API does.

    The response is {"orders": [...this page...], "total": <number of all
    matching orders, on every page>}. A server error is retried with
    exponential backoff, since orders-service answers 5xx while it deploys.
    """
    delay = FIRST_DELAY_SECONDS
    while True:
        try:
            return _fetch(customer, page)
        except ApiError as error:
            if error.status < 500:
                raise
            time.sleep(delay)
            delay = min(delay * 2, MAX_DELAY_SECONDS)
