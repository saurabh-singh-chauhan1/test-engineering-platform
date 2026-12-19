# bookstore (sample target repo for integration tests)

A small bookstore backend used to demo and test the integration-test writer (`testeng run --integration`).
Its code is spread over modules that only work together: `db` (SQLite), `catalog` (books and stock), `rates`
(an HTTP exchange-rate service) and `checkout` (an all-or-nothing order across all three). Its own tests cover only
the schema. `catalog.reserve` has a **planted bug**: its docstring says an order may take the last copies in stock,
but the code refuses to.

Run its own tests: `python -m pytest` from this folder.
