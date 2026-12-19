_CACHE: dict[str, int] = {}


def remember(key: str, value: int) -> None:
    _CACHE[key] = value


def lookup(key: str) -> int | None:
    return _CACHE.get(key)
