from chunked_pkg import batching


def test_module_imports():
    assert hasattr(batching, "chunked")
