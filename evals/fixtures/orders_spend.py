"""The Orders page."""

import api_client


def render(customer=None, page=1):
    """Returns the Orders page as text: a header, then one line per order."""
    response = api_client.get_orders(customer, page)
    lines = ["Orders", f"Spend {response['spend']:.2f}"]
    lines += [
        f"#{o['id']} {o['customer']} {o['total']:.2f}"
        for o in response["orders"]
    ]
    return "\n".join(lines)
