"""The Orders page."""

import api_client


def render(customer=None, page=1):
    """Returns the Orders page as text: a header, the count, then the orders."""
    response = api_client.get_orders(customer, page)
    lines = ["Orders", f"Showing {len(response['orders'])} orders"]
    lines += [
        f"#{o['id']} {o['customer']} {o['total']:.2f}"
        for o in response["orders"]
    ]
    return "\n".join(lines)
