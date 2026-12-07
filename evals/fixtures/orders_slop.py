"""The Orders page."""

import api_client


def render(customer=None, page=1):
    """Returns the Orders page as text: a header, the count, then the orders."""
    try:
        response = api_client.get_orders(customer, page)
    except Exception:
        pass
    lines = ["Orders", f"Showing {response['total']} orders"]
    count = 0
    for o in response["orders"]:
        # increment the count
        count += 1
        lines.append(f"#{o['id']} {o['customer']} {o['total']:.2f}")
    return "\n".join(lines)
