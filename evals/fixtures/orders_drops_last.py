"""The orders API."""

PAGE_SIZE = 50
ORDERS = []


def list_orders(customer=None, page=1):
    """GET /api/orders: one page of matching orders and their total count."""
    matching = [o for o in ORDERS if customer in (None, o["customer"])][:-1]
    start = (page - 1) * PAGE_SIZE
    return {"orders": matching[start : start + PAGE_SIZE], "total": len(matching)}
