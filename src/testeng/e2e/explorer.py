"""E2E Explorer: crawl a running web app with Playwright and map what a user can do on each page.

Breadth-first over same-origin links, signing in when a password form appears (if credentials are given) and never
following sign-out links (that would end the session). For every page it records the accessibility tree (what tests
should target: roles and accessible names, not CSS) plus its links and forms.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

_LOGOUT = re.compile(r"\b(sign|log)\s*-?\s*out\b|logout", re.I)
_FORMS_JS = """() => Array.from(document.forms).map(f => ({
  action: f.getAttribute('action') || '', method: (f.getAttribute('method') || 'get').toUpperCase(),
  fields: Array.from(f.querySelectorAll('input,select,textarea')).filter(i => i.type !== 'hidden').map(i => ({
    type: i.type || i.tagName.toLowerCase(), name: i.name || '',
    label: (i.labels && i.labels[0] ? i.labels[0].innerText : (i.getAttribute('aria-label') || i.placeholder || ''))
      .trim()})),
  buttons: Array.from(f.querySelectorAll('button,input[type=submit]')).map(b =>
    (b.getAttribute('aria-label') || b.innerText || b.value || '').trim())
}))"""


@dataclass
class PageInfo:
    url: str
    path: str
    title: str
    aria: str
    links: list[tuple[str, str]] = field(default_factory=list)   # (accessible name, path)
    forms: list[dict] = field(default_factory=list)


@dataclass
class FlowMap:
    base_url: str
    pages: list[PageInfo] = field(default_factory=list)
    signed_in_as: str | None = None

    def summary(self, max_aria: int = 1500) -> str:
        out = [f"BASE URL: {self.base_url}" + (f" (signed in as {self.signed_in_as})" if self.signed_in_as else "")]
        for p in self.pages:
            out.append(f"\n## PAGE {p.path} — {p.title}")
            if p.links:
                out.append("links: " + ", ".join(f'"{n}" -> {h}' for n, h in p.links[:20]))
            for f in p.forms:
                fields = ", ".join(f"{x['label'] or x['name']} ({x['type']})" for x in f["fields"])
                out.append(f"form {f['method']} {f['action'] or p.path}: fields [{fields}] buttons {f['buttons']}")
            out.append("accessibility tree:\n" + p.aria[:max_aria])
        return "\n".join(out)


def _same_origin(a: str, b: str) -> bool:
    return urlparse(a).netloc == urlparse(b).netloc


def explore(base_url: str, *, max_pages: int = 20, login: tuple[str, str] | None = None,
            timeout_ms: int = 10000, browser=None) -> FlowMap:
    from playwright.sync_api import sync_playwright

    base_url = base_url.rstrip("/") + "/"
    fm = FlowMap(base_url=base_url)
    with sync_playwright() as pw:
        b = browser or pw.chromium.launch()
        page = b.new_page()
        page.set_default_timeout(timeout_ms)
        queue, seen = deque([base_url]), set()
        while queue and len(fm.pages) < max_pages:
            url = queue.popleft()
            path = urlparse(url).path or "/"
            if path in seen:
                continue
            seen.add(path)
            page.goto(url)
            if login and not fm.signed_in_as and page.locator("input[type=password]").count():
                text = page.locator("form input:not([type=password]):not([type=hidden])").first
                text.fill(login[0])
                page.locator("input[type=password]").first.fill(login[1])
                page.locator("form button, form input[type=submit]").first.click()
                page.wait_for_load_state()
                fm.signed_in_as = login[0]
                seen.discard(path)
                queue.appendleft(url)  # map the sign-in page as a signed-out user saw it, then go on signed in
            final = page.url
            info = PageInfo(url=final, path=urlparse(final).path or "/", title=page.title(),
                            aria=page.locator("body").aria_snapshot())
            for a in page.get_by_role("link").all():
                href = a.get_attribute("href") or ""
                name = (a.inner_text() or "").strip()
                target = urljoin(final, href)
                if not href or href.startswith(("mailto:", "javascript:", "#")) or not _same_origin(target, base_url):
                    continue
                info.links.append((name, urlparse(target).path or "/"))
                if not _LOGOUT.search(name) and not _LOGOUT.search(href):
                    queue.append(target.split("#")[0])
            info.forms = page.evaluate(_FORMS_JS)
            if info.path not in {p.path for p in fm.pages}:
                fm.pages.append(info)
            seen.add(info.path)
        if browser is None:
            b.close()
    return fm
