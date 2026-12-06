"""SVG pictures drawn as PNGs. Many diagrams on the web are SVG, which the terminal cannot draw.

The offline Chrome that renders explainers draws each one as an <img> on a clear page: an SVG shown as an image runs
no script and loads nothing, and that Chrome has no network besides. What comes out is a PNG with the drawing's own
transparency (the caller puts it on the background it was drawn for), at most `longest` pixels wide (a small drawing
is drawn larger, being vector) and at most 4000 tall; or None for one that does not draw or draws nothing.
"""
from __future__ import annotations

import base64, io, shutil, tempfile, time
from pathlib import Path

from .store import FigureError

TALLEST = 4000


def rasterize(documents: list[bytes], longest: int = 1400, deadline: float | None = None, strict: bool = False) -> list[bytes | None]:
    """Each SVG as a PNG, or None for one that does not draw. Stops at `deadline` (the rest stay None). Without Chrome
    the SVGs stay undrawn and are left out; with `strict` (one picture the model asked for) that is said instead."""
    if not documents:
        return []
    out: list[bytes | None] = [None] * len(documents)
    folder = Path(tempfile.mkdtemp(prefix='opencode-figures-svg-'))
    try:
        from .cdp import Browser
        with Browser(longest + 40, 900, 1) as browser:
            for index, data in enumerate(documents):
                if deadline and time.time() > deadline:
                    break
                try:
                    out[index] = _draw(browser, folder, index, data, longest)
                except FigureError:
                    out[index] = None
    except FigureError:
        if strict:
            raise
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return out


def _draw(browser, folder: Path, index: int, data: bytes, longest: int) -> bytes | None:
    from PIL import Image, ImageStat
    page = folder / f'svg{index}.html'
    uri = 'data:image/svg+xml;base64,' + base64.b64encode(data).decode('ascii')
    page.write_text('<!doctype html><html><head><meta charset="utf-8"><style>html,body{margin:0;background:transparent}'
                    f'img{{display:block}}</style></head><body><img id="p" alt="" src="{uri}"></body></html>', encoding='utf-8')
    browser.open(page)
    box = browser.evaluate(f'''(async () => {{
      const image = document.getElementById('p')
      try {{ await image.decode() }} catch (error) {{ return null }}
      const frame = () => new Promise((done) => requestAnimationFrame(() => done()))
      const natural = image.naturalWidth
      const width = natural ? Math.round(Math.max(Math.min(natural, {longest}), Math.min(800, {longest}))) : 1000
      image.style.width = width + 'px'
      image.style.height = 'auto'
      await frame()
      let r = image.getBoundingClientRect()
      if (!r.width || !r.height) return null
      if (r.height > {TALLEST}) {{
        image.style.width = Math.floor(r.width * {TALLEST} / r.height) + 'px'
        await frame()
        r = image.getBoundingClientRect()
      }}
      return {{ x: r.x, y: r.y, width: Math.round(r.width), height: Math.min({TALLEST}, Math.round(r.height)) }}
    }})()''')
    if not box or box['width'] < 8 or box['height'] < 8:
        return None
    png = browser.screenshot(box['x'], box['y'], box['width'], box['height'])
    with Image.open(io.BytesIO(png)) as image:
        drawn = image.convert('RGBA')
        if drawn.getchannel('A').getextrema()[1] == 0:
            return None  # nothing drawn: an empty or broken SVG
        if drawn.getchannel('A').getextrema()[0] == 255 and max(ImageStat.Stat(drawn.convert('L')).stddev) < 1.0:
            return None  # drew one flat colour and nothing on it
    return png
