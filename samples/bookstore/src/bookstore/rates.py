"""Exchange rates from an HTTP service."""

import json
import urllib.request

RATES_URL = "https://rates.example.com/latest?base=USD"


def fetch_rates(url: str = RATES_URL, timeout: float = 5.0) -> dict[str, float]:
    """Download the exchange rates for 1 USD as {currency code: rate}, with upper-case codes.

    Raises RuntimeError if the service answers without any rates.
    """
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.load(response)
    rates = data.get("rates") or {}
    if not rates:
        raise RuntimeError("the rate service returned no rates")
    return {code.upper(): float(rate) for code, rate in rates.items()}


def convert(cents: int, currency: str, rates: dict[str, float]) -> float:
    """Convert an amount in US cents to `currency`, rounded to 2 decimals.

    USD needs no rate. Raises KeyError for a currency that has no rate.
    """
    currency = currency.upper()
    if currency == "USD":
        return round(cents / 100, 2)
    return round(cents / 100 * rates[currency], 2)
