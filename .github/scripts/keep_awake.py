"""Open the Streamlit Cloud app like a visitor so it does not go to sleep, and wake it if it already has.

Free Streamlit Cloud apps sleep after a stretch without visitors; a sleeping app shows a "get this app back up"
button instead of starting. A plain HTTP request does not count as a visit, so this uses a real browser.

Usage: APP_URL=https://<your-app>.streamlit.app python keep_awake.py
"""

from __future__ import annotations

import os
import sys
import time

from playwright.sync_api import sync_playwright

URL = os.environ["APP_URL"]
WAKE_BUTTON = "get this app back up"   # "Yes, get this app back up!"
LOADED_TEXT = "Test Engineering"       # the app's sidebar brand
TIMEOUT = 300                          # a woken app can take a few minutes to start


def main() -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
        end, woke = time.time() + TIMEOUT, False
        while time.time() < end:
            for frame in page.frames:  # Streamlit Cloud serves the app inside an iframe
                button = frame.get_by_role("button", name=WAKE_BUTTON)
                if not woke and button.count():
                    button.first.click()
                    woke = True
                    print("The app was asleep: clicked the wake-up button.", flush=True)
                if frame.locator('[data-testid="stApp"]').count() and frame.get_by_text(LOADED_TEXT).count():
                    print(f"The app is up{' (woken)' if woke else ''}: {URL}")
                    browser.close()
                    return 0
            time.sleep(5)
        page.screenshot(path="keep-awake.png", full_page=True)
        browser.close()
    print(f"The app did not load within {TIMEOUT} s: see the keep-awake screenshot.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
