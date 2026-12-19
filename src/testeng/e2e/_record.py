"""conftest.py copied next to generated E2E tests.

- Before each test: optional app reset (TESTENG_E2E_RESET_URL), so tests never depend on each other's data.
- During each test: records the app routes it exercises ("POST /tasks"), the E2E analogue of coverage.
- On failure: saves the page URL and its accessibility tree, which is what the Healer matches broken locators
  against.
"""

import json
import os
import re
import urllib.request
from urllib.parse import urlparse

import pytest

_ROUTES: dict = {}
_FAILURES: dict = {}


def _norm(path: str, query: str = "") -> str:
    """'/tasks/3/done' -> '/tasks/{id}/done'; query keys are kept ('/login?error'): a different outcome."""
    keys = sorted({kv.split("=", 1)[0] for kv in query.split("&") if kv})
    return re.sub(r"/\d+(?=/|$)", "/{id}", path or "/") + (f"?{'&'.join(keys)}" if keys else "")


@pytest.fixture(autouse=True)
def _testeng_e2e(request, page, base_url):
    reset = os.environ.get("TESTENG_E2E_RESET_URL")
    if reset:
        urllib.request.urlopen(urllib.request.Request(reset, method="POST"), timeout=10).read()
    timeout = int(os.environ.get("TESTENG_E2E_TIMEOUT_MS", "5000"))  # fail fast: a broken locator should not
    page.set_default_timeout(timeout)                                   # wait 30 s before the Healer can act
    from playwright.sync_api import expect

    expect.set_options(timeout=timeout)
    host = urlparse(base_url or "").netloc
    seen = set()

    def on_request(req):
        u = urlparse(req.url)
        if u.netloc == host and req.resource_type in ("document", "fetch", "xhr"):
            seen.add(f"{req.method} {_norm(u.path, u.query)}")

    page.on("request", on_request)
    yield
    _ROUTES[request.node.nodeid] = sorted(seen)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call" and rep.failed and "page" in item.funcargs:
        page = item.funcargs["page"]
        try:
            _FAILURES[item.nodeid] = {"url": page.url, "aria": page.locator("body").aria_snapshot(timeout=3000)}
        except Exception as e:  # the page may be gone
            _FAILURES[item.nodeid] = {"url": "", "aria": "", "error": str(e)}


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("TESTENG_E2E_RECORD")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"routes": _ROUTES, "failures": _FAILURES}, fh)
