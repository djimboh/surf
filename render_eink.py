"""Render dist/eink.html to greyscale PNGs for the Kindle e-ink frame.

Run after surf_engine.py has written dist/eink.html. Writes three 8-bit greyscale PNGs:
  dist/eink_landscape.png          1448 x 1072, how the page looks
  dist/eink_turn_clockwise.png     1072 x 1448, Kindle native size, for a Kindle turned clockwise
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
    img.rotate(90, expand=True).save(DIST / "eink_turn_clockwise.png", optimize=True)
    img.rotate(-90, expand=True).save(DIST / "eink_turn_anticlockwise.png", optimize=True)
    raw.unlink()
    print("Wrote eink_landscape.png, eink_turn_clockwise.png, eink_turn_anticlockwise.png")


if __name__ == "__main__":
    main()
