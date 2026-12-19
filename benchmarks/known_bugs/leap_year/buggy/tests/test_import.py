from leap_year_pkg import dates


def test_module_imports():
    assert hasattr(dates, "is_leap_year")
