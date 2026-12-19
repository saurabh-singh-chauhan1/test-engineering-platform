from flakylab.tags import unique_tags


def test_unique_tags_keeps_order():
    assert unique_tags(["red", "blue", "red"]) == ["red", "blue"]
