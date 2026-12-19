from percent_change_pkg import finance


def test_module_imports():
    assert hasattr(finance, "percent_change")
