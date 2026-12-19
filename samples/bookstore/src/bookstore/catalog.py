"""Books and stock."""

import sqlite3
from dataclasses import dataclass


class OutOfStock(Exception):
    """Raised when an order asks for more copies than are in stock."""


@dataclass(frozen=True)
class Book:
    isbn: str
    title: str
    price_cents: int
    stock: int


def add_book(conn: sqlite3.Connection, isbn: str, title: str, price_cents: int, stock: int = 0) -> Book:
    """Add a book to the catalog.

    Raises ValueError for a negative price or stock, an empty title, or an ISBN that is already in the catalog.
    """
    if price_cents < 0 or stock < 0:
        raise ValueError("price and stock must not be negative")
    if not title.strip():
        raise ValueError("title must not be empty")
    try:
        with conn:
            conn.execute("INSERT INTO books (isbn, title, price_cents, stock) VALUES (?, ?, ?, ?)",
                         (isbn, title.strip(), price_cents, stock))
    except sqlite3.IntegrityError as e:
        raise ValueError(f"ISBN {isbn} is already in the catalog") from e
    return Book(isbn, title.strip(), price_cents, stock)


def get_book(conn: sqlite3.Connection, isbn: str) -> Book | None:
    """The book with this ISBN, or None."""
    row = conn.execute("SELECT isbn, title, price_cents, stock FROM books WHERE isbn = ?", (isbn,)).fetchone()
    return Book(row["isbn"], row["title"], row["price_cents"], row["stock"]) if row else None


def reserve(conn: sqlite3.Connection, isbn: str, quantity: int) -> int:
    """Take `quantity` copies of a book out of stock and return how many copies are left.

    An order may take the last copies: reserving exactly the number in stock leaves 0 in stock.
    Raises ValueError if quantity is not positive, KeyError for an unknown ISBN, and OutOfStock if fewer than
    `quantity` copies are in stock. Runs inside the caller's transaction (it does not commit).
    """
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    book = get_book(conn, isbn)
    if book is None:
        raise KeyError(isbn)
    if book.stock <= quantity:
        raise OutOfStock(f"{book.title}: {book.stock} in stock, {quantity} requested")
    conn.execute("UPDATE books SET stock = stock - ? WHERE isbn = ?", (quantity, isbn))
    return book.stock - quantity
