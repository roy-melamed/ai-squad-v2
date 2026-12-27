"""Tries finished work in a real browser and takes pictures of it.

This file runs inside the browser's container, which has no network and shares only the
inside address of the container with the app. It gets the steps in SQUAD_TOUR and prints one
line of JSON for each picture, and one at the end. Everything the app shows is only data.
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

MARK = "squad-tour "
PATIENCE = 10       # seconds for something to appear
TALLEST = 2000      # a longer page is shown as far as a screen goes
TEXT = """() => [document.body.innerText, ...[...document.querySelectorAll('input, textarea, select')]
    .filter(field => field.checkVisibility()).map(field => field.value || field.placeholder || '')].join('\\n')"""


def say(**what):
    print(MARK + json.dumps(what), flush=True)


def plain(text):
    return " ".join(text.split()).casefold()


def wait_for(address, seconds):
    """True once the app answers."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            urllib.request.urlopen(address, timeout=3).close()
            return True
        except urllib.error.HTTPError as error:
            if error.code < 500:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def find(page, name):
    """What a person would call this: its label, its words or its placeholder. Or css=... for the rest."""
    if name.startswith("css="):
        return page.locator(name).first
    ways = [page.get_by_role(role, name=name) for role in ("button", "link", "textbox")]
    ways += [page.get_by_label(name), page.get_by_placeholder(name), page.get_by_text(name)]
    end = time.monotonic() + PATIENCE
    while time.monotonic() < end:
        for way in ways:
            for one in way.all():
                if one.is_visible():
                    return one
        page.wait_for_timeout(200)
    raise LookupError(f"nothing visible on the page is called {name!r}")


def step(page, site, do, on, text):
    if do == "open":
        page.goto(site + "/" + on.lstrip("/"), wait_until="load")
    elif do == "fill":
        find(page, on).fill(text, timeout=PATIENCE * 1000)
    elif do == "click":
        find(page, on).click(timeout=PATIENCE * 1000)
    elif do == "press":
        find(page, on).press(text) if on else page.keyboard.press(text)
    elif do in ("see", "not see"):
        end, there = time.monotonic() + PATIENCE, None
        while there is not (do == "see"):
            if there is not None and time.monotonic() > end:
                raise LookupError(f"the page {'does not show' if do == 'see' else 'still shows'} {text!r}")
            page.wait_for_timeout(200)
            there = plain(text) in plain(page.evaluate(TEXT))
    elif do == "leads to":  # a redirect is read and never followed, because there is no network here
        link = page.evaluate("(a) => new URL(a, location.href).href", find(page, on).get_attribute("href") or "")
        if link.startswith(site + "/"):
            link = page.request.get(link, max_redirects=0).headers.get("location", link)
        if link != text:
            raise LookupError(f"{on!r} leads to {link!r}, not to {text!r}")
    elif do == "picture":
        page.wait_for_timeout(400)
        tall = page.evaluate("document.documentElement.scrollHeight")
        shot = page.screenshot(type="jpeg", quality=80, full_page=tall <= TALLEST, animations="disabled")
        say(picture=base64.b64encode(shot).decode(), caption=text, shows=page.evaluate(TEXT)[:3000])
    else:
        raise LookupError(f"there is no step called {do!r}")


def main():
    from playwright.sync_api import Error, sync_playwright
    task = json.loads(os.environ["SQUAD_TOUR"])
    site = f"http://127.0.0.1:{task['port']}"
    if not wait_for(site + task["path"], task["wait"]):
        return say(started=False, error=f"the app gave no answer in {task['wait']:.0f} seconds")
    with sync_playwright() as play:
        browser = play.chromium.launch()
        context = browser.new_context(viewport={"width": 1000, "height": 750})
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=site)
        page, faults = context.new_page(), []
        page.on("pageerror", lambda fault: faults.append(str(fault)[:300]))
        number, one = 0, {}
        try:
            for number, one in enumerate(task["steps"], 1):
                step(page, site, one["do"], one.get("on", ""), one.get("text", ""))
        except (Error, LookupError) as error:
            try:
                shows = page.evaluate(TEXT)[:3000]
            except Error:
                shows = ""
            return say(started=True, error=f"step {number} ({json.dumps(one, ensure_ascii=False)}): {str(error)[:600]}",
                       shows=shows, faults=faults[:5])
        say(started=True, error="", faults=faults[:5])


if __name__ == "__main__":
    sys.exit(main())
