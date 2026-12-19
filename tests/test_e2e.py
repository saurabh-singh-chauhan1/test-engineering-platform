"""Phase 7: explore the sample web app in a real browser, generate and gate E2E tests (scripted LLM), then heal
them after a UI change (v2 renames a button and a field)."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.e2e.explorer import explore
from testeng.e2e.generate import e2e_issues, generate
from testeng.e2e.healer import apply, best_match, broken_locator, heal

pytestmark = pytest.mark.slow
APP = Path(__file__).resolve().parents[1] / "samples" / "todo_web" / "app.py"

HEADER = '''import re

from playwright.sync_api import Page, expect


def sign_in(page: Page) -> None:
    page.goto("/login")
    page.get_by_label("Username").fill("demo")
    page.get_by_label("Password").fill("demo")
    page.get_by_role("button", name="Sign in").click()
'''

TESTS = {
    "test_sign_in_shows_tasks": '''def test_sign_in_shows_tasks(page: Page):
    sign_in(page)
    expect(page).to_have_url(re.compile(r".*/tasks$"))
    expect(page.get_by_role("heading", name="Tasks")).to_be_visible()''',
    "test_wrong_password_shows_error": '''def test_wrong_password_shows_error(page: Page):
    page.goto("/login")
    page.get_by_label("Username").fill("demo")
    page.get_by_label("Password").fill("nope")
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("alert")).to_have_text("Wrong username or password")''',
    "test_add_task": '''def test_add_task(page: Page):
    sign_in(page)
    page.get_by_label("Task title").fill("Buy milk")
    page.get_by_role("button", name="Add task").click()
    expect(page.get_by_text("1 task left")).to_be_visible()''',
    "test_complete_task": '''def test_complete_task(page: Page):
    sign_in(page)
    page.get_by_label("Task title").fill("Walk dog")
    page.get_by_role("button", name="Add task").click()
    page.get_by_role("button", name="Mark Walk dog done").click()
    expect(page.get_by_text("0 tasks left")).to_be_visible()''',
    "test_about_page": '''def test_about_page(page: Page):
    page.goto("/about")
    expect(page.locator("h1")).to_have_text("About")''',
    "test_sign_out": '''def test_sign_out(page: Page):
    sign_in(page)
    page.get_by_role("link", name="Log out").click()
    expect(page.get_by_role("link", name="Sign in")).to_be_visible()''',
    "test_signed_in_banner": '''def test_signed_in_banner(page: Page):
    sign_in(page)
    expect(page.get_by_text("Signed in as demo")).to_be_visible()''',
}
FIXES = {
    "test_about_page": TESTS["test_about_page"].replace('page.locator("h1")', 'page.get_by_role("heading", level=1)'),
    "test_sign_out": TESTS["test_sign_out"].replace('name="Log out"', 'name="Sign out"'),
}


def _file(tests: dict[str, str]) -> str:
    return HEADER + "".join(f"\n\n{code}\n" for code in tests.values())


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def app_server():
    procs = []

    def start(variant: str = "v1") -> str:
        port = _port()
        env = {**__import__("os").environ, "TODO_VARIANT": variant}
        procs.append(subprocess.Popen([sys.executable, str(APP), str(port)], env=env))
        url = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                return url
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("sample app did not start")
    yield start
    for p in procs:
        p.terminate()


def test_explorer_maps_pages_forms_and_signs_in(app_server):
    url = app_server()
    fm = explore(url, login=("demo", "demo"), max_pages=10)
    paths = [p.path for p in fm.pages]
    assert "/login" in paths and "/tasks" in paths and "/about" in paths and "/logout" not in paths
    tasks = next(p for p in fm.pages if p.path == "/tasks")
    assert 'textbox "Task title"' in tasks.aria and 'button "Add task"' in tasks.aria
    form = next(f for f in tasks.forms if f["method"] == "POST")
    assert form["fields"][0]["label"] == "Task title" and form["buttons"] == ["Add task"]
    assert fm.signed_in_as == "demo" and "PAGE /tasks" in fm.summary()


def test_static_e2e_policy():
    file_issues, units = e2e_issues(HEADER + "\n\n" + TESTS["test_about_page"] + '''


def test_waits(page: Page):
    page.goto("http://example.com/x")
    page.wait_for_timeout(500)
''')
    assert any("CSS/XPath" in m for m in units["test_about_page"])
    assert {"fixed wait" in m for m in units["test_waits"]} == {True, False}
    assert any("absolute URL" in m for m in units["test_waits"]) and any("no expect" in m for m in units["test_waits"])


def test_healer_matching():
    aria = '- main:\n  - textbox "Title" [required]\n  - button "Create task"\n  - link "Sign out"'
    assert broken_locator('waiting for get_by_role("button", name="Add task")') == ("role:button", "Add task")
    assert broken_locator('  - waiting for get_by_label("Task title")') == ("label", "Task title")
    assert best_match("role:button", "Add task", aria)[0] == "Create task"
    assert best_match("label", "Task title", aria)[0] == "Title"
    assert best_match("role:button", "Delete everything", aria) is None   # nothing similar: no guess


def test_generate_gate_and_heal(app_server, tmp_path):
    url = app_server("v1")
    calls = []

    def respond(schema, system, prompt):
        calls.append(schema)
        if schema == "GeneratedTests":
            return {"code": _file(TESTS)}
        assert "ACCESSIBILITY TREE AT FAILURE" in prompt or "CSS/XPath" in prompt
        return {"code": _file(TESTS | FIXES), "changes": ["role locator", "real link name"]}

    router = LLMRouter(Provider("scripted", ScriptedLLM(respond), cloud=False), None, budget=10)
    out_dir = tmp_path / "e2e"
    res = generate(router, url, out_dir, login=("demo", "demo"), reset_url=f"{url}/reset", max_pages=10)
    assert calls == ["GeneratedTests", "FixedTests"]
    # set cover over routes: complete_task subsumes add_task and sign_in; the banner test adds nothing
    assert set(res.accepted) == {"test_complete_task", "test_wrong_password_shows_error", "test_about_page",
                                 "test_sign_out"}
    assert {"POST /tasks/{id}/done", "POST /tasks"} <= set(res.accepted["test_complete_task"])
    assert "GET /login?error" in res.accepted["test_wrong_password_shows_error"]
    assert all("redundant" in res.rejected[n] for n in ("test_add_task", "test_sign_in_shows_tasks",
                                                        "test_signed_in_banner"))
    accepted_file = out_dir / "test_e2e_generated.py"
    assert 'get_by_role("heading", level=1)' in accepted_file.read_text() and "test_add_task" not in \
        accepted_file.read_text()

    # the UI changes: "Add task" -> "Create task", "Task title" -> "Title"
    v2 = app_server("v2")
    report = heal(out_dir, v2, reset_url=f"{v2}/reset")
    changes = {(p.old, p.new) for p in report.proposals}
    assert changes == {("Task title", "Title"), ("Add task", "Create task")}
    assert all(p.verified for p in report.proposals) and not report.still_failing
    assert '-    page.get_by_role("button", name="Add task").click()' in report.patch
    assert "Add task" in accepted_file.read_text()          # nothing changes until a person applies it
    apply(report, out_dir)
    assert 'name="Create task"' in accepted_file.read_text()
