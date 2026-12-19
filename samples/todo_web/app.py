"""Sample web app for the E2E explorer and the locator healer.

    python samples/todo_web/app.py [port]            # v1
    TODO_VARIANT=v2 python samples/todo_web/app.py   # v2: renamed button and field, to demo self-healing

Sign in with demo / demo. State is in memory (one list per process), reset with POST /reset.
"""

from __future__ import annotations

import html
import os
import sys

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

V2 = os.environ.get("TODO_VARIANT") == "v2"
ADD_LABEL = "Create task" if V2 else "Add task"
FIELD_LABEL = "Title" if V2 else "Task title"

app = FastAPI()
TASKS: list[dict] = []


def page(title: str, body: str, user: str | None = None) -> HTMLResponse:
    nav = '<a href="/">Home</a> · <a href="/tasks">Tasks</a> · <a href="/about">About</a> · ' + (
        f'Signed in as {html.escape(user)} · <a href="/logout">Sign out</a>' if user else '<a href="/login">Sign in</a>')
    return HTMLResponse(f"<!doctype html><html><head><title>{title} · Todo</title></head><body>"
                        f"<nav>{nav}</nav><main><h1>{title}</h1>{body}</main></body></html>")


def user_of(request: Request) -> str | None:
    return request.cookies.get("user")


@app.get("/")
def home(request: Request):
    return page("Todo", "<p>A tiny task list.</p>", user_of(request))


@app.get("/about")
def about(request: Request):
    return page("About", "<p>Sample app for the Test Engineering Platform.</p>", user_of(request))


@app.get("/login")
def login_form(request: Request, error: str = ""):
    msg = '<p role="alert">Wrong username or password</p>' if error else ""
    return page("Sign in", msg + '<form method="post" action="/login">'
                '<label>Username <input name="username" autocomplete="username"></label> '
                '<label>Password <input name="password" type="password"></label> '
                '<button type="submit">Sign in</button></form>', user_of(request))


@app.post("/login")
def login(username: str = Form(""), password: str = Form("")):
    if (username, password) != ("demo", "demo"):
        return RedirectResponse("/login?error=1", status_code=303)
    resp = RedirectResponse("/tasks", status_code=303)
    resp.set_cookie("user", username)
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie("user")
    return resp


@app.get("/tasks")
def tasks(request: Request):
    user = user_of(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    items = "".join(
        f'<li>{"<s>" if t["done"] else ""}{html.escape(t["title"])}{"</s>" if t["done"] else ""}'
        + ("" if t["done"] else f' <form method="post" action="/tasks/{i}/done" style="display:inline">'
           f'<button type="submit" aria-label="Mark {html.escape(t["title"])} done">Done</button></form>') + "</li>"
        for i, t in enumerate(TASKS))
    left = sum(1 for t in TASKS if not t["done"])
    return page("Tasks", f'<form method="post" action="/tasks"><label>{FIELD_LABEL} <input name="title" required>'
                f'</label> <button type="submit">{ADD_LABEL}</button></form>'
                f'<p>{left} task{"s" if left != 1 else ""} left</p><ul>{items}</ul>', user)


@app.post("/tasks")
def add_task(request: Request, title: str = Form("")):
    if user_of(request) and title.strip():
        TASKS.append({"title": title.strip(), "done": False})
    return RedirectResponse("/tasks", status_code=303)


@app.post("/tasks/{index}/done")
def done(index: int, request: Request):
    if user_of(request) and 0 <= index < len(TASKS):
        TASKS[index]["done"] = True
    return RedirectResponse("/tasks", status_code=303)


@app.post("/reset")
def reset():
    TASKS.clear()
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8800, log_level="warning")
