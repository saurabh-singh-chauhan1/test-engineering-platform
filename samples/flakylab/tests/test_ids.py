from flakylab.ids import pick_winner


def test_winner_is_not_last():
    assert pick_winner(["ann", "bob", "cy"]) != "cy"
