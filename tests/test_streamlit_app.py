"""The Streamlit app: read-only without the password, unlocks with it, and starts jobs on the background queue."""

from __future__ import annotations

from pathlib import Path

import pytest

APP = str(Path(__file__).resolve().parents[1] / "streamlit_app.py")


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    pytest.importorskip("streamlit")
    monkeypatch.setenv("TESTENG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TESTENG_NO_DEMO", "1")
    monkeypatch.delenv("TESTENG_DB_URL", raising=False)
    from streamlit.testing.v1 import AppTest

    def make(password: str = ""):
        monkeypatch.setenv("APP_PASSWORD", password) if password else monkeypatch.delenv("APP_PASSWORD", raising=False)
        at = AppTest.from_file(APP, default_timeout=60)
        at.run()
        assert not at.exception, at.exception
        return at
    return make


def _text(at) -> str:
    return " ".join(str(getattr(e, "value", "")) for e in [*at.info, *at.markdown, *at.caption, *at.title])


def test_without_a_password_it_is_read_only(app_env):
    at = app_env()
    assert at.title[0].value == "Repositories"
    assert "Runs are off" in _text(at)
    assert not at.text_input  # no repository box, no password box


def test_the_password_unlocks_adding_a_repo(app_env):
    at = app_env(password="s3cret")
    assert "Enter the password" in _text(at)
    at.text_input[0].input("wrong")
    at.button[1].click().run()  # the form's Unlock button: typing and submitting is one step
    assert not at.session_state.unlocked
    assert "Wrong password" in " ".join(e.value for e in at.error)
    at.text_input[0].input("s3cret")
    at.button[1].click().run()
    assert at.session_state.unlocked
    sample = next(b for b in at.button if b.label == "samples/shopcart")
    sample.click().run()
    assert not at.exception, at.exception
    assert at.title[0].value == "shopcart"
