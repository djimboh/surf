"""Render dist/eink.html to greyscale PNGs for the Kindle e-ink frame.

Run after surf_engine.py has written dist/eink.html. Writes two 8-bit greyscale PNGs:
  dist/eink_landscape.png          1448 x 1072, how the page looks
  dist/eink_turn_anticlockwise.png 1072 x 1448, Kindle native size, for a Kindle turned anticlockwise
"""
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

W, H = 1448, 1072  # Paperwhite 4 screen (300 ppi), landscape
DIST = Path("dist")


def main():
    page_path = (DIST / "eink.html").resolve()
    if not page_path.exists():
        raise SystemExit("dist/eink.html not found. Run surf_engine.py first.")

    raw = DIST / "_eink_raw.png"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
        page.goto(page_path.as_uri(), wait_until="networkidle")
        page.evaluate("() => document.fonts.ready")  # make sure DM Sans has loaded
        page.screenshot(path=str(raw))
        browser.close()

    img = Image.open(raw).convert("L")  # 8-bit greyscale
    if img.size != (W, H):
        raise SystemExit(f"Unexpected screenshot size {img.size}, expected {(W, H)}")
    img.save(DIST / "eink_landscape.png", optimize=True)
    img.rotate(-90, expand=True).save(DIST / "eink_turn_anticlockwise.png", optimize=True)
    raw.unlink()
    print("Wrote eink_landscape.png, eink_turn_anticlockwise.png")
    render_logos()


def render_logos():
    """dist/logo.png (black on transparent, for the widget) and dist/apple-touch-icon.png (home screen icon)."""
    svg_path = DIST / "logo.svg"
    if not svg_path.exists():
        return
    svg = svg_path.read_text(encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 256, "height": 256}, device_scale_factor=1)
        page.set_content(f'<body style="margin:0;background:transparent">{svg}</body>')
        page.screenshot(path=str(DIST / "logo.png"), omit_background=True, clip={"x": 0, "y": 0, "width": 256, "height": 256})
        page.set_viewport_size({"width": 180, "height": 180})
        small = svg.replace('width="256" height="256"', 'width="120" height="120"')
        page.set_content('<body style="margin:0;background:#f5f3ee;display:flex;align-items:center;'
                         'justify-content:center;height:180px">' + small + '</body>')
        page.screenshot(path=str(DIST / "apple-touch-icon.png"))
        browser.close()
    print("Wrote logo.png, apple-touch-icon.png")


if __name__ == "__main__":
    main()
