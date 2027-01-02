"""Draw frontend/og-image.png, the 1200x630 link preview, in the site's style.

Colours and type come from frontend/tokens.css and the landing page's hero. The
indicator count is read from tracker/analyzer.py, so it can't drift again.

    python scripts/make_og.py

Needs: pip install playwright pillow && playwright install chromium
"""
import base64
import io
import re
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
FONT = base64.b64encode((ROOT / "frontend/fonts/inter-latin.woff2").read_bytes()).decode()
LOGO = '<path d="M2 27 L11 11 L16 19 L22 6 L30 27 Z" fill="url(#g)"/>' \
       '<path d="M22 6 L19.6 11 L24.4 11 Z" fill="#0A0B0D"/>'

# One public function per indicator in analyzer.py (RSI, MACD, Bollinger, ...).
INDICATORS = len(re.findall(r"^def [a-z]", (ROOT / "tracker/analyzer.py").read_text(encoding="utf-8"), re.M))

HTML = f"""<!DOCTYPE html><meta charset="utf-8"><style>
@font-face {{ font-family: Inter; font-weight: 100 900; src: url(data:font/woff2;base64,{FONT}) format("woff2"); }}
* {{ margin: 0; box-sizing: border-box; }}
body {{ width: 1200px; height: 630px; padding: 64px 80px; background: #0A0B0D; color: #9BA2AD;
       font-family: Inter, sans-serif; display: flex; flex-direction: column; }}
.brand {{ display: flex; align-items: center; gap: 12px; font-size: 28px; font-weight: 600; color: #F4F5F7;
         letter-spacing: -0.02em; }}
h1 {{ margin-top: 48px; font-size: 92px; font-weight: 700; letter-spacing: -0.035em; line-height: 1.04;
     color: #F4F5F7; }}
.sub {{ margin-top: 26px; font-size: 28px; line-height: 1.45; max-width: 980px; }}
.foot {{ margin-top: auto; padding-top: 26px; border-top: 1px solid rgba(255,255,255,.16); display: flex; gap: 56px;
        font-size: 24px; }}
.foot b {{ color: #F4F5F7; font-weight: 600; }}
.foot .url {{ margin-left: auto; color: #8DB8FF; font-weight: 500; }}
</style>
<div class="brand"><svg viewBox="0 0 32 32" width="36" height="36"><defs>
<linearGradient id="g" x1="0" y1="1" x2="0" y2="0">
<stop offset="0" stop-color="#1E40AF"/><stop offset="1" stop-color="#60A5FA"/>
</linearGradient></defs>{LOGO}</svg>Tradeski</div>
<h1>Ask Ski.<br>Own your portfolio.</h1>
<p class="sub">Live prices, Federal Reserve data and news sentiment, explained against your actual holdings.</p>
<div class="foot"><span><b>Real-time</b> prices</span><span><b>{INDICATORS}</b> hand-written indicators</span>
<span><b>Options</b> lab</span><span class="url">tradeski.dev</span></div>"""


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 630})
            page.set_content(HTML)
            page.evaluate("document.fonts.ready")
            raw = page.screenshot()
        finally:
            browser.close()
    Image.open(io.BytesIO(raw)).convert("RGB").save(ROOT / "frontend/og-image.png", optimize=True)
    print(f"wrote frontend/og-image.png ({INDICATORS} indicators)")


if __name__ == "__main__":
    main()
