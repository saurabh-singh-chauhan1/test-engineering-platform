"""Checkout: stock, prices and currencies together."""

import sqlite3
from collections.abc import Callable

from .catalog import get_book, reserve
from .rates import convert, fetch_rates


def checkout(conn: sqlite3.Connection, items: dict[str, int], currency: str = "USD",
             rates_source: Callable[[], dict[str, float]] = fetch_rates) -> int:
    """Place an order for `items` ({isbn: quantity}) and return the new order's id.

    All or nothing: if any book is unknown or out of stock, no stock is taken and no order is stored.
    The order total is stored in `currency`; rates come from the rate service, and USD orders never call it.
    Raises ValueError for an empty order, KeyError for an unknown ISBN or currency, OutOfStock as `reserve` does.
    """
    if not items:
        raise ValueError("an order needs at least one item")
    rates = {} if currency.upper() == "USD" else rates_source()
    total_cents = 0
    with conn:  # one transaction: any exception rolls back every reservation
        for isbn, quantity in items.items():
            book = get_book(conn, isbn)
            if book is None:
                raise KeyError(isbn)
            reserve(conn, isbn, quantity)
            total_cents += book.price_cents * quantity
        total = convert(total_cents, currency, rates)
        order_id = conn.execute("INSERT INTO orders (currency, total) VALUES (?, ?)",
                                (currency.upper(), total)).lastrowid
        conn.executemany("INSERT INTO order_lines (order_id, isbn, quantity) VALUES (?, ?, ?)",
                         [(order_id, isbn, quantity) for isbn, quantity in items.items()])
    return order_id
