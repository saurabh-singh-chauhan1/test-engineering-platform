from flakylab.cache import lookup, remember


def test_remember_stores_value():
    remember("user", 7)
    assert lookup("user") == 7


def test_lookup_missing_key():
    assert lookup("user") is None


def test_lookup_other_key():
    assert lookup("other") is None
