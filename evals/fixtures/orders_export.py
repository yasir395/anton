"""The Orders page."""

import csv
import io

import api_client


def render(customer=None, page=1):
    """Returns the Orders page as text: a header, then one line per order."""
    response = api_client.get_orders(customer, page)
    lines = ["Orders"]
    lines += [
        f"#{o['id']} {o['customer']} {o['total']:.2f}"
        for o in response["orders"]
    ]
    return "\n".join(lines)


def export_csv(customer=None):
    """Returns every order matching the filter as CSV, for the download."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "customer", "total"])
    page = 1
    while True:
        response = api_client.get_orders(customer, page)
        for o in response["orders"]:
            writer.writerow([o["id"], o["customer"], f"{o['total']:.2f}"])
        if page * api_client.PAGE_SIZE >= response["total"]:
            return out.getvalue()
        page += 1
