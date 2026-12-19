from duration_pkg import timefmt


def test_module_imports():
    assert hasattr(timefmt, "parse_duration")
