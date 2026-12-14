"""Record the landing-page replay (a stored benchmark run, no model calls) as WebM + poster, and as a GIF.

Needs Playwright and Pillow (not app dependencies) and the dev server on :8100. Usage:
    python scripts/record_demo.py out/
then copy out/demo.webm and out/poster.jpg to web/static/ (demo.webm, demo-poster.jpg) and out/demo.gif to docs/.
Set PLAYWRIGHT_CHROME to a Chrome binary if Playwright's own browser isn't installed.
"""
import io
import os
import shutil
import sys
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

OUT = Path(sys.argv[1])
CHROME = os.environ.get("PLAYWRIGHT_CHROME")
BASE = "http://localhost:8100/"
W, H = 880, 620
HOLD = 5.0  # seconds the finished answer stays on screen
FINISHED = "document.querySelector('.replay-progress')?.textContent.includes('numbers checked')"

# The replay section on its own, on the desk colour. The page scrolls so the newest step, then the answer card, is in view.
HARNESS = """<!doctype html><html><head>{head}
<style>html,body{{margin:0;background:var(--desk);}} .wrap{{padding:20px;}} .replay{{margin:0;max-width:none;}}
.replay-controls{{visibility:hidden;}}</style></head>
<body><div class="wrap">{section}</div><script src="{script}"></script>
<script>new MutationObserver(function () {{
  var card = document.querySelector('.replay-card');
  var top = card ? card.getBoundingClientRect().top + window.scrollY - 12 : document.body.scrollHeight;
  window.scrollTo({{top: top, behavior: 'smooth'}});
}}).observe(document.body, {{childList: true, subtree: true}});</script></body></html>"""


def harness_html(browser) -> str:
    page = browser.new_page(viewport={"width": 1366, "height": 900})
    page.goto(BASE)
    page.wait_for_selector("#replay")
    head = page.evaluate("() => [...document.querySelectorAll('link[rel=stylesheet]')].map(l => l.outerHTML).join('')")
    section = page.evaluate("() => document.getElementById('replay').outerHTML")
    script = page.evaluate("() => [...document.scripts].find(s => s.src.includes('replay.js')).src")
    page.close()
    return HARNESS.format(head=head, section=section, script=script)


def open_harness(context, html):
    # Served from the app's own origin, so replay.js can fetch replay.json.
    context.route(BASE + "demo-harness", lambda r: r.fulfill(body=html, content_type="text/html"))
    page = context.new_page()
    page.goto(BASE + "demo-harness")
    return page


def record_video(browser, html):
    ctx = browser.new_context(viewport={"width": W, "height": H}, record_video_dir=str(OUT / "raw"),
                              record_video_size={"width": W, "height": H})
    page = open_harness(ctx, html)
    page.wait_for_function(FINISHED, timeout=40000)
    time.sleep(HOLD)
    page.screenshot(path=str(OUT / "poster.png"))
    video = page.video
    ctx.close()
    shutil.move(video.path(), OUT / "demo.webm")


def capture_frames(browser, html) -> list[tuple[float, bytes]]:
    ctx = browser.new_context(viewport={"width": W, "height": H})
    page = open_harness(ctx, html)
    frames, end, start = [], None, time.time()
    while not (end and time.time() > end) and time.time() - start < 40:
        frames.append((time.time(), page.screenshot()))
        if end is None and page.evaluate(FINISHED):
            end = time.time() + HOLD
        time.sleep(0.06)
    ctx.close()
    return frames


def write_gif(frames):
    images, durations = [], []
    for i, (t, png) in enumerate(frames):
        image = Image.open(io.BytesIO(png)).convert("RGB").resize((W * 3 // 4, H * 3 // 4), Image.LANCZOS)
        ms = int(((frames[i + 1][0] if i + 1 < len(frames) else t + 0.1) - t) * 1000)
        if images and image.tobytes() == images[-1].tobytes():  # same picture: hold the last frame longer
            durations[-1] += ms
            continue
        images.append(image)
        durations.append(max(ms, 40))
    durations[-1] = 3000
    paletted = [im.quantize(colors=128, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE) for im in images]
    paletted[0].save(OUT / "demo.gif", save_all=True, append_images=paletted[1:], duration=durations, loop=0, optimize=True)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME) if CHROME else p.chromium.launch()
        html = harness_html(browser)
        record_video(browser, html)
        frames = capture_frames(browser, html)
        browser.close()
    write_gif(frames)
    Image.open(OUT / "poster.png").convert("RGB").save(OUT / "poster.jpg", quality=85)
    for name in ("demo.webm", "demo.gif", "poster.jpg"):
        print(name, round((OUT / name).stat().st_size / 1e6, 2), "MB")


if __name__ == "__main__":
    main()
