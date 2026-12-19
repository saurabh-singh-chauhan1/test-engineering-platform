from flakylab.clock import greeting


def test_greeting_is_known():
    assert greeting() in ("Good morning", "Good afternoon", "Good evening")
