"""Recapture every screenshot of Tradeski from the live site, in one visit.

Writes docs/screenshots/*.png, docs/screenshots/demo.gif and frontend/img/*.webp.
Nothing is mocked: the page is the deployed one and the numbers are whatever it
shows at the time. The saved-screen shot needs a screen saved on an earlier day,
so the script saves it against the previous day's real screener file and then
reopens it with today's.

    python scripts/capture_screenshots.py             # everything
    python scripts/capture_screenshots.py screener    # only some parts

Parts: landing, dashboard, screener, options. The GIF is rebuilt only when all
of them run. A run wakes the sleeping Render backend once, so don't schedule it.
Update the numbers in README.md's and landing.html's alt text afterwards.

Needs: pip install playwright pillow && playwright install chromium, and the
GitHub CLI (to find the previous screener file).
"""
import io
import subprocess
import sys
import urllib.request
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

SITE = "https://www.tradeski.dev"
API = "https://tradeski.onrender.com"
REPO = "Danny-397/Tradeski"
ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "docs" / "screenshots"
WEBP = ROOT / "frontend" / "img"
PARTS = ("landing", "dashboard", "screener", "options")
# Any of these on screen means the page is not showing finished, live content.
NOT_READY = "#wake-toast, #demo-banner"

frames = []


def shoot(page, name=None, webp=False, frame=False):
    page.mouse.move(0, 0)
    page.wait_for_timeout(700)
    bad = page.locator(NOT_READY)
    if any(bad.nth(i).is_visible() for i in range(bad.count())):
        raise SystemExit(f"{name or 'frame'}: a waking or offline banner is showing")
    raw = page.screenshot()
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if name:
        img.save(SHOTS / f"{name}.png", optimize=True)
    if webp:
        img.save(WEBP / f"{name}.webp", quality=82, method=6)
    if frame:
        frames.append(img)
    print("captured", name or "frame", flush=True)


def scroll_to(page, selector):
    """Put the element just under the sticky header (the site's scroll-padding allows for it)."""
    page.eval_on_selector(selector, "el => el.scrollIntoView({block: 'start', behavior: 'instant'})")


def landing(page):
    page.goto(f"{SITE}/?live=1")
    page.wait_for_function("""() => [...document.querySelectorAll('.ps-price')].every(e => /\\d/.test(e.textContent))
        && !document.getElementById('ps-note').textContent""", timeout=60000)
    page.evaluate("document.fonts.ready")
    shoot(page, "landing")


def dashboard(page):
    page.goto(f"{SITE}/app?live=1&symbol=NVDA")
    page.wait_for_selector("#news-feed a, #news-feed .news-item", timeout=60000)
    page.wait_for_selector(".main-svg .trace", state="attached", timeout=60000)
    candle = page.get_by_role("button", name="Candle", exact=True)
    candle.click()
    page.wait_for_timeout(5000)
    shoot(page, "dashboard", webp=True, frame=True)


def previous_screener():
    """The screener file from before the latest day's rebuild."""
    shas = subprocess.run(
        ["gh", "api", f"repos/{REPO}/activity?ref=refs/heads/screener-data&per_page=6", "--jq", ".[].after"],
        capture_output=True, text=True, check=True).stdout.split()
    days = []
    for sha in shas:
        url = f"https://raw.githubusercontent.com/{REPO}/{sha}/screener.json"
        body = urllib.request.urlopen(url, timeout=60).read()
        day = body[:3000].split(b'"prices_as_of":')[1].split(b'"')[1]
        if days and day != days[0]:
            return body
        days.append(day)
    raise SystemExit("no earlier screener file found")


def screener(page):
    old = previous_screener()
    pattern = "**/screener-data/screener.json"

    def open_modal():
        page.goto(f"{SITE}/app?live=1&symbol=NVDA")
        page.wait_for_selector(".main-svg .trace", state="attached", timeout=60000)
        page.locator(".screener-btn", has_text="Screener").click()
        page.wait_for_selector("#scr-body-rows tr td:nth-child(5)", timeout=60000)

    page.route(pattern, lambda r: r.fulfill(
        status=200, content_type="application/json", headers={"Access-Control-Allow-Origin": "*"}, body=old))
    open_modal()
    page.select_option("#scr-preset", "momentum")
    page.click("#scr-save")
    page.fill("#scr-save-name", "Momentum leaders")
    page.click("#scr-save-ok")
    page.wait_for_timeout(800)

    page.unroute(pattern)
    open_modal()
    page.select_option("#scr-preset", "momentum")
    shoot(page, frame=True)
    page.select_option("#scr-saved", label=page.locator("#scr-saved option", has_text="Momentum leaders").inner_text())
    page.wait_for_selector("#scr-saved-note:not([hidden])")
    shoot(page, "screener", webp=True, frame=True)
    page.get_by_text("Show only new").click()
    shoot(page, frame=True)


def options(page):
    page.goto(f"{SITE}/options.html?live=1&symbol=AAPL")
    page.wait_for_selector("#opt-chain-body tr td", timeout=90000)
    hide = page.locator("#opt-intro-close")
    if hide.is_visible():
        hide.click()
    page.wait_for_timeout(2500)
    page.evaluate("window.scrollTo(0, 0)")
    shoot(page, "options-chain", frame=True)

    # An expiry before the next earnings date, so the payoff is not under an earnings warning.
    labels = page.locator("#opt-expiry option").all_inner_texts()
    before = [x for x in labels if "earnings" not in x and int(x.split("(")[1].split("d")[0]) >= 14]
    if before:
        page.select_option("#opt-expiry", label=before[-1])
        page.wait_for_timeout(6000)
    page.click('.opt-tab[data-tab="strategy"]')
    page.click('.opt-preset-card[data-preset="iron_condor"]')
    page.wait_for_selector("#opt-payoff .main-svg", timeout=60000)
    page.wait_for_timeout(2500)
    scroll_to(page, "#opt-results")
    shoot(page, "options-strategy", webp=True, frame=True)
    page.click("#opt-ivshift-crush")
    page.wait_for_timeout(1500)
    shoot(page, frame=True)
    scroll_to(page, "#opt-scenarios-block")
    shoot(page, frame=True)

    page.evaluate("window.scrollTo(0, 0)")
    page.click('.opt-tab[data-tab="compare"]')
    page.wait_for_selector("#cmp-table .cmp-pick", timeout=60000)
    page.locator("#cmp-quick button", has_text="Up 5%").click()
    page.click("#cmp-rank")
    page.wait_for_selector("#cmp-clear-target:not([hidden])", timeout=60000)
    page.wait_for_timeout(2500)
    page.evaluate("window.scrollTo(0, 0)")
    shoot(page, "options-compare", frame=True)


def write_gif(width=960, ms=2800):
    out = [f.resize((width, round(f.height * width / f.width)), Image.LANCZOS)
           .quantize(256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE) for f in frames]
    out[0].save(SHOTS / "demo.gif", save_all=True, append_images=out[1:], duration=ms, loop=0, optimize=True)
    print(f"wrote demo.gif: {len(out)} frames, {len(out) * ms / 1000:.0f} s")


def main():
    wanted = sys.argv[1:] or list(PARTS)
    urllib.request.urlopen(f"{API}/health", timeout=120).read()     # wake it before the pages ask
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            for part in PARTS:
                if part in wanted:
                    globals()[part](page)
        finally:
            browser.close()
    if set(wanted) == set(PARTS):
        write_gif()


if __name__ == "__main__":
    main()
