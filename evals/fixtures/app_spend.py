"""The orders API."""

PAGE_SIZE = 50
ORDERS = []


def list_orders(customer=None, page=1):
    """GET /api/orders: one page of matching orders, their count and spend."""
    matching = [o for o in ORDERS if customer in (None, o["customer"])]
    start = (page - 1) * PAGE_SIZE
    return {
        "orders": matching[start : start + PAGE_SIZE],
        "total": len(matching),
        "spend": sum(o["total"] for o in matching),
    }
