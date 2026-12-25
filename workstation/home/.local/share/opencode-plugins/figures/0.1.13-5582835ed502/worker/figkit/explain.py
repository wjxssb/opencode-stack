"""A stepped explainer: a small self-contained page an agent writes, turned into frames the terminal can step through.

The agent writes a module: markup, styles and one script that calls `Explainer.define({ controls, steps, render })`
(worker/kit/explainer.js). This wraps it into one HTML file with the kit inlined, renders every step of every
combination of options in a headless Chrome that has no network, and writes beside the frames a manifest the
terminal reads (`*.explainer.json`). The page itself is what opens in the browser: the same module, live.

Modules can be kept in a library by name and rendered again with other data (`window.EXPLAINER_DATA`).
"""
from __future__ import annotations

import hashlib, html, io, json, math, os, re, shutil
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageMath

from . import store
from .cdp import Browser
from .store import FigureError

KIT = Path(__file__).resolve().parent.parent / 'kit'
WIDTH, HEIGHT, SCALE = 960, 900, 1.5
MAX_FRAMES, MAX_VARIANTS, MAX_STEPS = 64, 16, 64
TALLEST = 4000  # px in the page: the most one step's frame can be
MAX_SOURCE = 400_000
FONT = '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'


def library() -> Path:
    return store.root() / 'library'


def _module_name(name: str) -> str:
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,48}', name or ''):
        raise FigureError('A module name is 2 to 49 lowercase letters, digits or dashes (for example "matrix-steps").')
    return name


def modules() -> list[dict]:
    """The library: modules kept by earlier sessions plus the ones that ship with the kit."""
    found = {}
    for base in (KIT / 'modules', library()):
        if base.is_dir():
            for folder in sorted(base.iterdir()):
                meta = folder / 'module.json'
                if (folder / 'module.html').is_file() and meta.is_file():
                    try:
                        info = json.loads(meta.read_text(encoding='utf-8'))
                    except ValueError:
                        continue
                    found[folder.name] = {'module': folder.name, 'title': info.get('title', ''), 'about': info.get('about', ''), 'data': info.get('data'),
                                          'source': str(folder / 'module.html')}
    return list(found.values())


def _drawn_little(frames: list[bytes]) -> list[str]:
    """What the frames say without being looked at: every one nearly blank (seen: a module's helpers built shapes and
    never appended them, so twelve frames showed only a row of chips, and the model went on to read files to find out
    why), or every step the same picture."""
    from PIL import Image, ImageChops, ImageStat
    if not frames:
        return []
    inks, previous, same = [], None, True
    for data in frames:
        with Image.open(io.BytesIO(data)) as frame:
            grey = frame.convert('L')
            grey.thumbnail((320, 320))
        background = max(range(256), key=lambda level: grey.histogram()[level])
        differs = ImageChops.difference(grey, Image.new('L', grey.size, background)).point(lambda value: 255 if value > 24 else 0)
        inks.append(ImageStat.Stat(differs).mean[0] / 255)
        if previous is not None and previous.size == grey.size and ImageStat.Stat(ImageChops.difference(previous, grey)).mean[0] > 0.5:
            same = False
        previous = grey
    notes = []
    # Measured on 17 explainers: the broken one drew 0.0000 of its stage in every frame; the thinnest real one (a
    # pendulum in fine lines) 0.0066 at most.
    if max(inks) < 0.001:
        notes.append('Every frame is blank: build each step\'s picture and append it to the stage render() is given '
                     '(stage.append(...)); shapes made but not appended are not drawn.')
    if same and len(frames) > 1:
        notes.append('Every step draws the same frame: render(step) should draw what changes at that step.')
    return notes


def _load_module(name: str) -> tuple[str, dict]:
    for base in (library(), KIT / 'modules'):
        folder = base / _module_name(name)
        if (folder / 'module.html').is_file():
            meta = json.loads((folder / 'module.json').read_text(encoding='utf-8')) if (folder / 'module.json').is_file() else {}
            return (folder / 'module.html').read_text(encoding='utf-8'), meta
    known = ', '.join(item['module'] for item in modules()) or 'none yet'
    raise FigureError(f'No module named "{name}" in the library (known: {known}).')


def _module_line(page_text: str, source: str, line: int | None) -> str:
    """' (module line N: <its text>)' for a page line inside the module; '' otherwise."""
    if not line:
        return ''
    start = page_text[:page_text.find('\n<body>\n') + 8].count('\n') + 1  # the module's first line in the page
    index = line - start
    lines = source.split('\n')
    if 0 <= index < len(lines):
        return f' (module line {index + 1}: {lines[index].strip()[:120]})'
    return ''


def _closed(source: str) -> tuple[str, list[str]]:
    """The module with any <script> or <style> it opened and never closed closed at its end. A module that stops
    without its </script> made the browser read the rest of the page (</body></html>) as code, and the page failed
    with a syntax error the module never contained."""
    notes = []
    for tag in ('script', 'style'):
        opened = len(re.findall(rf'<{tag}\b', source, re.I))
        closed = len(re.findall(rf'</{tag}\s*>', source, re.I))
        if opened > closed:
            source = source.rstrip() + f'\n</{tag}>' * (opened - closed)
            notes.append(f'the module opened <{tag}> without closing it; it was closed at the end')
    return source, notes


def _syntax_errors(browser, source: str) -> list[str]:
    """Syntax errors of the module's own scripts, by module line: what a page that never ran its script hit."""
    found = []
    lines = source.split('\n')
    for match in re.finditer(r'<script\b[^>]*>(.*?)</script\s*>', source, re.S | re.I):
        code, start = match.group(1), source[:match.start(1)].count('\n')
        result = browser.send('Runtime.compileScript', {'expression': code, 'sourceURL': 'module.js', 'persistScript': False})
        detail = result.get('exceptionDetails')
        if detail:
            line = start + detail.get('lineNumber', 0)
            text = lines[line].strip()[:120] if line < len(lines) else ''
            message = ((detail.get('exception') or {}).get('description') or detail.get('text') or 'SyntaxError').split('\n')[0]
            # The parser names the line where it gave up; the slip (an unclosed bracket, a missing comma) is often a
            # few lines above it.
            context = '\n'.join(f'  {number + 1:>4} | {lines[number][:110]}' for number in range(max(0, line - 4), min(len(lines), line + 1)))
            script_lines = code.split('\n')
            at = sum(len(item) + 1 for item in script_lines[:detail.get('lineNumber', 0)]) + detail.get('columnNumber', 0)
            found.append(f'{message} (module line {line + 1}: {text})\nThe lines up to it (the slip is often a line or two above):\n{context}'
                         + _brackets_note(code, at, start, lines))
    return found


def _brackets_note(code: str, at: int, start: int, lines: list[str]) -> str:
    """Which brackets were open where the parser gave up, by module line. "missing ) after argument list" is reported
    at the `;` after a call, not at the call left open (seen: a model checked its module with node and awk to find
    the kit.h( it never closed)."""
    stack, stray = _open_brackets(code, at)

    def where(offset: int) -> str:
        number = start + code[:offset].count('\n')
        return f'module line {number + 1}: {lines[number].strip()[:80]}' if number < len(lines) else f'module line {number + 1}'

    if stray:
        closer, offset = stray
        if stack:
            return f'\nThe `{closer}` at {where(offset)} meets the `{stack[-1][0]}` opened at {where(stack[-1][1])}.'
        return f'\nThe `{closer}` at {where(offset)} closes nothing that is open.'
    if not stack:
        return ''
    shown = [f'`{bracket}` from {where(offset)}' for bracket, offset in reversed(stack[-2:])]
    return '\nStill open there, innermost first: ' + '; '.join(shown)


_CLOSING = {')': '(', ']': '[', '}': '{'}
# After these a `/` starts a regular expression; after a name, a number or a closing bracket it divides.
_REGEX_AFTER = set('(,=:[!&|?{};+-*%<>~^') | {'', 'return', 'typeof', 'case', 'do', 'else', 'in', 'of', 'new', 'delete',
                                                'void', 'throw', 'instanceof', 'yield', 'await'}


def _open_brackets(code: str, stop: int) -> tuple[list[tuple[str, int]], tuple[str, int] | None]:
    """The brackets still open at offset `stop` of a script, outermost first, as (bracket, offset); and a closing
    bracket before `stop` that matched none. Strings, template text, comments and regular expressions are skipped."""
    stack: list[tuple[str, int]] = []
    i, end, last = 0, min(max(stop, 0), len(code)), ''
    while i < end:
        c = code[i]
        if c.isspace():
            i += 1
        elif code.startswith('//', i):
            i = end if code.find('\n', i) < 0 else code.find('\n', i)
        elif code.startswith('/*', i):
            i = end if code.find('*/', i + 2) < 0 else code.find('*/', i + 2) + 2
        elif c in '"\'':
            i, last = _skip_string(code, i), 'x'
        elif c == '`' or (c == '}' and stack and stack[-1][0] == '${'):
            if c == '}':
                stack.pop()
            i, opened = _skip_template(code, i + 1)
            if opened is not None:
                stack.append(('${', opened))
            last = 'x'
        elif c == '/':
            if last in _REGEX_AFTER:
                i, last = _skip_regex(code, i), 'x'
            else:
                i, last = i + 1, '/'
        elif c.isalnum() or c in '_$':
            j = i
            while j < len(code) and (code[j].isalnum() or code[j] in '_$'):
                j += 1
            i, last = j, code[i:j]
        elif c in '([{':
            stack.append((c, i))
            i, last = i + 1, c
        elif c in _CLOSING:
            if not stack or stack[-1][0] != _CLOSING[c]:
                return stack, (c, i)
            stack.pop()
            i, last = i + 1, c
        else:
            i, last = i + 1, c
    return stack, None


def _skip_string(code: str, i: int) -> int:
    quote, j = code[i], i + 1
    while j < len(code) and code[j] not in (quote, '\n'):
        j += 2 if code[j] == '\\' else 1
    return j + 1


def _skip_template(code: str, j: int) -> tuple[int, int | None]:
    """From inside template text: past its closing backtick, or past the next `${` (returned as opened)."""
    while j < len(code):
        if code[j] == '\\':
            j += 2
        elif code[j] == '`':
            return j + 1, None
        elif code.startswith('${', j):
            return j + 2, j
        else:
            j += 1
    return j, None


def _skip_regex(code: str, i: int) -> int:
    j, in_class = i + 1, False
    while j < len(code) and code[j] != '\n':
        if code[j] == '\\':
            j += 2
            continue
        if code[j] == '/' and not in_class:
            j += 1
            break
        in_class = (in_class and code[j] != ']') or (not in_class and code[j] == '[')
        j += 1
    while j < len(code) and code[j].isalpha():
        j += 1
    return j


# What may stand right after a string literal in a script: space, an operator, punctuation that ends an expression.
# A quote inside a string that is followed by anything else (a CJK character, full-width punctuation, a letter or a
# digit) cannot have ended the string: it is a quotation mark of the text.
_AFTER_LITERAL = set(' \t\r\n,;)]}+-*/%:.?=!&|<>^~') | {''}
_KEYWORDS_AFTER_LITERAL = ('in', 'instanceof', 'of')


def _straight_quotes(source: str) -> tuple[str, list[str]]:
    """The module with quotation marks of the text written as straight quotes inside a string ("…"丢失物体"…") made
    curly, so the string no longer ends there; and the quoted words, to say what changed. Seen 2026-12-07: a module
    stopped parsing at 丢失物体在画面哪个方位, quoted with ASCII " inside a "…" caption. Only scripts are read, and the
    caller uses the result only when it compiles where the module did not."""
    fixed, said = [], []
    last = 0
    for match in re.finditer(r'(<script\b[^>]*>)(.*?)(</script\s*>)', source, re.S | re.I):
        code, changed = _straight_quotes_in(match.group(2), said)
        fixed.append(source[last:match.start(2)] + code)
        last = match.end(2)
    fixed.append(source[last:])
    return ''.join(fixed), said


def _straight_quotes_in(code: str, said: list[str]) -> tuple[str, bool]:
    out, i, last, changed = [], 0, '', False
    while i < len(code):
        c = code[i]
        if c.isspace():
            out.append(c); i += 1
        elif code.startswith('//', i) or code.startswith('/*', i):
            end = code.find('\n', i) if code[i + 1] == '/' else code.find('*/', i + 2)
            end = len(code) if end < 0 else end + (0 if code[i + 1] == '/' else 2)
            out.append(code[i:end]); i = end
        elif c in '"\'':
            j, inner, opened = i + 1, [], True
            body = [c]
            while j < len(code) and code[j] != '\n':
                ch = code[j]
                if ch == '\\':
                    body.append(code[j:j + 2]); j += 2; continue
                if ch == c:
                    after = code[j + 1] if j + 1 < len(code) else ''
                    word = re.match(r'[A-Za-z_$][\w$]*', code[j + 1:])
                    if after in _AFTER_LITERAL or (word and word.group(0) in _KEYWORDS_AFTER_LITERAL):
                        break  # this one ends the string
                    before = code[j - 1] if j > i + 1 else ''
                    if c == "'" and before.isalpha() and after.isalpha() and before.isascii() and after.isascii():
                        mark = '’'  # it's, don't
                    else:
                        mark = ('“' if opened else '”') if c == '"' else ('‘' if opened else '’')
                        opened = not opened
                    body.append(mark); inner.append(j); j += 1; changed = True
                    continue
                body.append(ch); j += 1
            text = ''.join(body)
            if inner:
                words = re.findall(r'[“‘][^”’]*[”’]', text) or [text[1:25]]
                said.extend(words)
            out.append(text + (code[j] if j < len(code) and code[j] == c else ''))
            i = j + (1 if j < len(code) and code[j] == c else 0)
            last = 'x'
        elif c == '`':
            # template text keeps any quote; its ${…} parts are code, read on until the closing backtick
            j = i + 1
            while j < len(code) and code[j] != '`':
                j += 2 if code[j] == '\\' else 1
            out.append(code[i:j + 1]); i = j + 1; last = 'x'
        elif c == '/' and last in _REGEX_AFTER:
            j = _skip_regex(code, i); out.append(code[i:j]); i = j; last = 'x'
        elif c.isalnum() or c in '_$':
            j = i
            while j < len(code) and (code[j].isalnum() or code[j] in '_$'):
                j += 1
            out.append(code[i:j]); last = code[i:j]; i = j
        else:
            out.append(c); last = c; i += 1
    return ''.join(out), changed


class _Repaired(Exception):
    """Raised inside a render to run it again with the module whose quotes were repaired."""
    def __init__(self, source: str, said: list[str]):
        super().__init__('repaired')
        self.source, self.said = source, said


def _step_context(step: int, variant: dict) -> str:
    """Where in the steps render() was: an array indexed by step and one step too short read as "undefined is not
    iterable" with no number to compare (seen 2026-12-04)."""
    return f'\nrender() was called with step = {step} (counted from 0) of {variant["steps"]} steps for these options.'


def _module_lines(problems: list[str], document: str, source: str) -> list[str]:
    """The page's own problem lines, with a page line number turned into the module's line and its text."""
    def mapped(problem: str) -> str:
        match = re.search(r' \(line (\d+)\)$', problem)
        where = _module_line(document, source, int(match.group(1))) if match else ''
        return problem[:match.start()] + where if where else problem
    return [mapped(problem) for problem in problems]


def page(title: str, source: str, data, theme: str = 'dark') -> str:
    """The module as one self-contained HTML document."""
    lang = 'zh' if re.search(r'[一-鿿]', title + source[:4000]) else 'en'
    # A "</script>" inside JSON would end the element early.
    payload = json.dumps(data, ensure_ascii=False).replace('</', '<\\/')
    return '\n'.join([
        '<!doctype html>',
        f'<html lang="{lang}" data-theme="{"light" if theme == "light" else "dark"}">',
        '<head>',
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f'<title>{html.escape(title)}</title>',
        f'<style>\n{(KIT / "explainer.css").read_text(encoding="utf-8")}</style>',
        f'<script>\nwindow.EXPLAINER_DATA = {payload};\n{(KIT / "explainer.js").read_text(encoding="utf-8")}</script>',
        '</head>',
        '<body>',
        source,
        '</body>',
        '</html>',
    ])


def _label(values: dict, controls: list[dict]) -> str:
    parts = []
    for control in controls:
        option = next((item for item in control['options'] if item['value'] == values.get(control['id'])), None)
        parts.append(f"{control['label']} {option['label'] if option else values.get(control['id'])}")
    return ' · '.join(parts)


# What one render shows its author at full size: about 12k image tokens at 980 per megapixel. A frame's smallest text
# (11 px in the page, 16 px in the frame) is legible only near the size it was rendered at: the 420 px tiles of one
# sheet drew it 5 px high (seen 2026-11-22: "the note text is small but visible", and 3 of 12 frames never shown).
REVIEW_PIXELS = 12_000_000
SHEET_SIDE = 2000
BACKDROP = (11, 11, 13)


def _font(size: int):
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        return ImageFont.load_default()


def _opaque(data: bytes) -> Image.Image:
    """A frame over the page's own dark backdrop: its rounded corners are transparent."""
    image = Image.open(io.BytesIO(data)).convert('RGBA')
    backdrop = Image.new('RGBA', image.size, BACKDROP + (255,))
    backdrop.alpha_composite(image)
    return backdrop.convert('RGB')


def _over(data: bytes, ground: tuple[int, int, int]) -> Image.Image:
    """A screenshot as it is seen over `ground`: what is transparent in it shows the ground."""
    with Image.open(io.BytesIO(data)) as image:
        picture = image.convert('RGBA')
    backdrop = Image.new('RGBA', picture.size, ground + (255,))
    backdrop.alpha_composite(picture)
    return backdrop.convert('RGB')


def _fitted(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + '…', font=font) > width:
        text = text[:-1]
    return text + '…'


def _labelled(label: str, data: bytes) -> bytes:
    """A frame at the size it was rendered, under a band naming its step and options, as lossless PNG."""
    frame = _opaque(data)
    band = 40
    out = Image.new('RGB', (frame.width, frame.height + band), BACKDROP)
    draw = ImageDraw.Draw(out)
    font = _font(24)
    draw.text((14, 7), _fitted(draw, label, font, frame.width - 28), font=font, fill=(214, 214, 222))
    out.paste(frame, (0, band))
    buffer = io.BytesIO()
    out.save(buffer, 'PNG', compress_level=6)
    return buffer.getvalue()


def _sheet(frames: list[tuple[str, bytes]]) -> bytes:
    """Every frame small on one sheet, each under its label: the whole at a glance, at most SHEET_SIDE wide."""
    font = _font(20)
    columns = next(count for count in (1, 2, 3, 4, 5, 6, 8) if len(frames) <= count * count or count == 8)
    gap, band = 14, 30
    cell = min(640, (SHEET_SIDE - gap) // columns - gap)
    tiles = []
    for label, data in frames:
        image = _opaque(data)
        image.thumbnail((cell, cell), Image.LANCZOS)
        tiles.append((label, image))
    rows = (len(tiles) + columns - 1) // columns
    tall = max(image.height for _, image in tiles)
    sheet = Image.new('RGB', (columns * (cell + gap) + gap, rows * (tall + band + gap) + gap), BACKDROP)
    draw = ImageDraw.Draw(sheet)
    for slot, (label, image) in enumerate(tiles):
        x = gap + (slot % columns) * (cell + gap)
        y = gap + (slot // columns) * (tall + band + gap)
        draw.text((x + 2, y + 2), _fitted(draw, label, font, cell - 4), font=font, fill=(200, 200, 208))
        sheet.paste(image, (x, y + band))
    out = io.BytesIO()
    sheet.save(out, 'JPEG', quality=92, subsampling=0)
    return out.getvalue()


FAINT = 3.0  # WCAG's least contrast for large text; below it text is hard to make out
# The least contrast a drawn mark must have, somewhere, with what is behind it to count as seen: WCAG 1.4.11's for a graphic a person
# must make out. Every mark the kit draws has far more (evidence/perceptible.json: every kind and tone, both themes).
SEEN = 3.0
COURSE = 5  # pieces of a mark's course (2 px each, as the kit cuts it) read together: a stretch of about 10 px that loses a good part of its ink is lost
SMALLEST = 10  # px in the page: the terminal draws a frame at its page size
# A frame this tall (CSS px) or taller whose drawing takes less than this share of it is mostly empty: the terminal shows
# the frame at its own width, so what is drawn is shown small (seen 2026-11-23: a classifier row in the top 110 px of
# an 851 px frame). A short frame (one note) is not judged.
SPARSE_FRAME = 400
SPARSE = 0.12


def _colour(value) -> tuple[float, float, float, float] | None:
    match = re.fullmatch(r'rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)', str(value or '').strip())
    if not match:
        return None
    alpha = match.group(4)
    alpha = 1.0 if alpha is None else float(alpha[:-1]) / 100 if alpha.endswith('%') else float(alpha)
    return float(match.group(1)), float(match.group(2)), float(match.group(3)), alpha


def _luminance(image) -> Image.Image:
    """Relative luminance of every pixel of an image (WCAG's, sRGB taken as gamma 2.2), as a float image."""
    r, g, b = (band.convert('F') for band in image.convert('RGB').split())
    return ImageMath.eval('0.2126 * (r / 255.0) ** 2.2 + 0.7152 * (g / 255.0) ** 2.2 + 0.0722 * (b / 255.0) ** 2.2', r=r, g=g, b=b)


def _strongest_contrast(drawn: Image.Image, ground: Image.Image, box) -> float:
    """The most any pixel in `box` of `drawn` contrasts with the same pixel of `ground` (WCAG's ratio of luminances)."""
    a, b = drawn.crop(box), ground.crop(box)
    return ImageMath.eval('(max(a, b) + 0.05) / (min(a, b) + 0.05)', a=a, b=b).getextrema()[1]


def _contrast(a, b) -> float:
    def luminance(colour):
        def channel(value):
            value /= 255
            return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        r, g, b = (channel(value) for value in colour[:3])
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    light, dark = sorted((luminance(a), luminance(b)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _used(frame: bytes) -> float:
    """The share of a frame its drawing takes: the box around everything that differs from the card's ground, inside
    the card's own border."""
    image = _opaque(frame).convert('L')
    inset = max(4, round(6 * SCALE))
    inner = image.crop((inset, inset, max(inset + 1, image.width - inset), max(inset + 1, image.height - inset)))
    inner.thumbnail((400, 400))
    histogram = inner.histogram()
    ground = max(range(256), key=lambda level: histogram[level])
    box = ImageChops.difference(inner, Image.new('L', inner.size, ground)).point(lambda value: 255 if value > 24 else 0).getbbox()
    return (box[2] - box[0]) * (box[3] - box[1]) / (inner.width * inner.height) if box else 0.0


def _meeting_texts(texts: list[dict]) -> list[int]:
    """The texts (their element indexes) whose first box meets another text's box: read each with only its own glyphs taken out."""
    boxes = [(item.get('element'), rect) for item in texts for rect in item.get('rects') or []]
    boxes = [(index, rect) for index, rect in boxes if isinstance(index, int) and rect]
    meeting = set()
    for n, (a, ra) in enumerate(boxes):
        for b, rb in boxes[n + 1:]:
            if a != b and ra[0] < rb[0] + rb[2] and rb[0] < ra[0] + ra[2] and ra[1] < rb[1] + rb[3] and rb[1] < ra[1] + ra[3]:
                meeting.update((a, b))
    return sorted(meeting)


def _ink(shown: Image.Image, without: Image.Image) -> int:
    """How many pixels of a box the glyphs change (any channel by more than 6)."""
    a, b = shown.load(), without.load()
    return sum(1 for y in range(shown.height) for x in range(shown.width) if max(abs(s - t) for s, t in zip(a[x, y][:3], b[x, y][:3])) > 6)


def _lines(item: dict) -> list[tuple[list[float], str | None]]:
    """A text's lines as they are drawn, each with the way it runs: its line boxes (client rects; one box for an SVG text) and the
    direction found from the letters inside each, never from a move between lines (review codex-56 finding 2, codex-57 finding 2)."""
    rects = [[value * SCALE for value in rect] for rect in item.get('rects') or []]
    alongs = item.get('alongs') or []
    return [(rect, alongs[index] if index < len(alongs) else item.get('along')) for index, rect in enumerate(rects)]


def _inside(point: tuple[float, float], corners: list) -> bool:
    """Whether a point lies in a convex quadrilateral given by its corners in order round it (either way round)."""
    signs = set()
    for index, (ax, ay) in enumerate(corners):
        bx, by = corners[(index + 1) % len(corners)]
        cross = (bx - ax) * (point[1] - ay) - (by - ay) * (point[0] - ax)
        if abs(cross) > 1e-9:
            signs.add(cross > 0)
    return len(signs) < 2


# a channel value's light, linear (WCAG's relative luminance is made of these), looked up rather than worked out per pixel
_LINEAR = [value / 255 / 12.92 if value / 255 <= 0.04045 else ((value / 255 + 0.055) / 1.055) ** 2.4 for value in range(256)]


def _ratio(a, b) -> float:
    """WCAG's contrast ratio of two pixels."""
    one = 0.2126 * _LINEAR[a[0]] + 0.7152 * _LINEAR[a[1]] + 0.0722 * _LINEAR[a[2]]
    two = 0.2126 * _LINEAR[b[0]] + 0.7152 * _LINEAR[b[1]] + 0.0722 * _LINEAR[b[2]]
    return (max(one, two) + 0.05) / (min(one, two) + 0.05)


def _is_ink(a, b) -> bool:
    """Whether a pixel differs from the same pixel without the ink: any channel by more than 6."""
    return max(abs(m - n) for m, n in zip(a[:3], b[:3])) > 6


def _ink_gone(had, had_bare, kept, kept_bare, least: float) -> bool:
    """Whether one pixel of ink (`had` over `had_bare` with nothing cutting it) is lost as it shows (`kept` over `kept_bare`): gone
    altogether, or kept so faint it no longer reads. Faint is told as contrast, the measure the text and mark checks read by: ink
    that shows under `least` (their least contrast, 3:1) having kept less than half of what it stood out by. A mask at 10% over a
    line or a decimal point leaves a difference, and no line or point a person can make out (review codex-61, finding 1: a line's
    middle at 1.17:1 passed as ink kept); a label faded to 90% loses a little at the edges of its letters, and reads."""
    if not _is_ink(kept, kept_bare):
        return True
    before, after = _ratio(had, had_bare), _ratio(kept, kept_bare)
    return after < least and after - 1 < 0.5 * (before - 1)


def _ink_lost(whole: Image.Image, whole_bare: Image.Image, shown: Image.Image, bare: Image.Image, shape: list | None = None,
              least: float = FAINT, excused: tuple | None = None, core: float = 1.0) -> tuple[int, int]:
    """In one box (and within `shape`, a quadrilateral in the box's pixels, when given): the pixels of ink with nothing cutting it,
    and how many of them are lost as it shows, gone or too faint (_ink_gone). `excused`, a pair of pictures of the box: where they
    differ, other data is drawn, and the pixel is not counted (data over data is no loss). `core`: only ink that stands out from
    what is behind it by at least this contrast is counted (a letter's strokes, not the soft edge round them, which the browser
    smooths a little differently for the same letter drawn twice)."""
    p, q, r, t = whole.load(), whole_bare.load(), shown.load(), bare.load()
    e, f = (excused[0].load(), excused[1].load()) if excused else (None, None)
    full = lost = 0
    for y in range(whole.height):
        for x in range(whole.width):
            if not _is_ink(p[x, y], q[x, y]) or (shape is not None and not _inside((x + 0.5, y + 0.5), shape)):
                continue
            if not (e is not None and _is_ink(e[x, y], f[x, y])) and (core <= 1 or _ratio(p[x, y], q[x, y]) >= core):
                full += 1
                lost += _ink_gone(p[x, y], q[x, y], r[x, y], t[x, y], least)
    return full, lost


def _pieces_ink(whole: Image.Image, whole_bare: Image.Image, shown: Image.Image, bare: Image.Image, pieces: list,
                origin: tuple[float, float] = (0.0, 0.0), scale: tuple[float, float] = (SCALE, SCALE), bounds: tuple | None = None,
                least: float = FAINT, excused: tuple | None = None, core: float = 1.0) -> tuple[list[int], list[int]]:
    """For each piece of a text or a mark (a quadrilateral, its corners in page px, from `origin` at `scale` to the pictures' pixels;
    only within `bounds` in those pixels, when given): the pixels of its ink with nothing cutting it, and how many of them are no ink
    as it shows. The one measure of what a clip or mask took, for a letter as for a stretch of a line (review codex-60, finding 2)."""
    full, lost = [], []
    for corners in pieces:
        points = [((x - origin[0]) * scale[0], (y - origin[1]) * scale[1]) for x, y in corners]
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        box = [max(0, int(min(xs))), max(0, int(min(ys))), min(shown.width, int(max(xs) + 0.999)), min(shown.height, int(max(ys) + 0.999))]
        if bounds is not None:
            box = [max(box[0], int(bounds[0])), max(box[1], int(bounds[1])), min(box[2], int(bounds[2] + 0.999)), min(box[3], int(bounds[3] + 0.999))]
        if len(points) != 4 or box[2] - box[0] < 1 or box[3] - box[1] < 1:
            full.append(0), lost.append(0)
            continue
        box = tuple(box)
        inside = [(px - box[0], py - box[1]) for px, py in points]
        has, gone = _ink_lost(whole.crop(box), whole_bare.crop(box), shown.crop(box), bare.crop(box), inside, least,
                              excused and (excused[0].crop(box), excused[1].crop(box)), core)
        full.append(has), lost.append(gone)
    return full, lost


def _lost_locally(full: list[int], lost: list[int], window: int) -> bool:
    """Whether some stretch of a line, a letter or so wide, lost a good part of its ink: a digit cut from a long label is lost there,
    whatever the rest of the label holds (review codex-57, finding 1: a "0" was 1.79% of a long label's ink)."""
    window = max(3, window)
    for start in range(max(1, len(full) - window + 1)):
        has, gone = sum(full[start:start + window]), sum(lost[start:start + window])
        if gone > max(3, 0.25 * has):
            return True
    return False


def _text_batches(texts: list[dict]) -> list[list[int]]:
    """The measured texts (their node indexes) in groups whose boxes (each line's, with 4 px round it) meet no other's in the group:
    each group is drawn again in one picture (Explainer.textReference), so a text's reference holds no other text's ink, even where
    the page draws one over another's box (a label on a box that covers another label)."""
    batches, taken = [], []
    for item in texts:
        if not isinstance(item.get('node'), int) or item.get('unmeasured') or not item.get('rects'):
            continue
        boxes = [(x - 4, y - 4, x + w + 4, y + h + 4) for x, y, w, h in item['rects']]
        meets = lambda other: any(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3] for a in boxes for b in other)
        for batch, used in zip(batches, taken):
            if not meets(used):
                batch.append(item['node']), used.extend(boxes)
                break
        else:
            batches.append([item['node']]), taken.append(list(boxes))
    return batches


# how far, in device pixels, a letter drawn again may land from where it shows: Explainer.textReference checks every letter lands where
# it is drawn to within one (_letters_lost)
REACH = 1
# a stroke pixel that keeps under this share of the ink it is drawn with is taken out of the letter, not dimmed with it: a slit, a
# cut, a cover (a fade that keeps the letter readable keeps far more of every pixel, and is read by contrast)
TAKEN = 0.25
# stroke pixels taken out of one letter that cut it: a slit one device pixel high across a stem two or three wide is a cut a person sees
# (over every replayed text not cut, no letter lost more than one stroke pixel but where a line or a cover crosses it)
SLIT = 3


def _letters_lost(whole: Image.Image, whole_ink: Image.Image, shown_ink: Image.Image, ground: Image.Image, glyphs: list) -> list[tuple[int, int, int, int]]:
    """For each letter (a quadrilateral in page px), as it is drawn again (`whole` over `whole_bare`) and as it shows (`shown` over
    `bare`): (its ink, the part of its ink kept, its strokes, its strokes taken out). Ink is how far a pixel stands from what is behind
    it, all three channels. The letter drawn again is first laid on the letter as it shows, once for the whole letter: of the places
    within REACH device pixels round, the one where the two agree most (the same letter is set on the pixel grid a little apart on the
    page and on the stage). Only where it lands is moved, never how much is kept: then each pixel is read on its own, and a stroke
    pixel (at the least contrast, FAINT) that keeps under TAKEN of its ink is taken out, however much the pixels round it keep (review
    codex-64, finding 3: two device rows of every three masked through the stems of an "I" were each a pixel from ink, and passed)."""
    # (`whole_ink`, `shown_ink`: the pictures' differences from what is behind them, channel by channel, made once per picture)
    out = []
    p, q = whole.load(), ground.load()
    for corners in glyphs:
        points = [(x * SCALE, y * SCALE) for x, y in corners]
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        box = (max(0, int(min(xs))), max(0, int(min(ys))), min(shown_ink.width, int(max(xs) + 0.999)), min(shown_ink.height, int(max(ys) + 0.999)))
        if len(points) != 4 or box[2] - box[0] < 1 or box[3] - box[1] < 1:
            out.append((0, 0, 0, 0))
            continue
        outer = (max(0, box[0] - REACH), max(0, box[1] - REACH), min(shown_ink.width, box[2] + REACH), min(shown_ink.height, box[3] + REACH))
        width = outer[2] - outer[0]
        kept_at = [r + g + b if r > 6 or g > 6 or b > 6 else 0 for r, g, b in shown_ink.crop(outer).getdata()]
        drawn = []  # (index in outer, ink, a stroke)
        inner = box[2] - box[0]
        # a letter set upright is its box: every pixel centre in the box is in it
        upright = len({round(x, 6) for x in xs}) <= 2 and len({round(y, 6) for y in ys}) <= 2
        left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
        for index, (r, g, b) in enumerate(whole_ink.crop(box).getdata()):
            if r > 6 or g > 6 or b > 6:
                x, y = box[0] + index % inner, box[1] + index // inner
                if (left <= x + 0.5 <= right and top <= y + 0.5 <= bottom) if upright else _inside((x + 0.5, y + 0.5), points):
                    drawn.append(((y - outer[1]) * width + x - outer[0], r + g + b, _ratio(p[x, y], q[x, y]) >= FAINT))
        best, shift = -1, 0
        for dy in range(-REACH, REACH + 1):
            for dx in range(-REACH, REACH + 1):
                if not (outer[0] <= box[0] + dx and box[2] + dx <= outer[2] and outer[1] <= box[1] + dy and box[3] + dy <= outer[3]):
                    continue
                offset = dy * width + dx
                agree = sum(ink * kept_at[at + offset] for at, ink, _ in drawn)
                if agree > best or (agree == best and not (dx or dy)):
                    best, shift = agree, offset
        ink = sum(ink for _, ink, _ in drawn)
        kept = sum(min(ink, kept_at[at + shift]) for at, ink, _ in drawn)
        strokes = sum(1 for _, _, stroke in drawn if stroke)
        taken = sum(1 for at, ink, stroke in drawn if stroke and kept_at[at + shift] < TAKEN * ink)
        if drawn and (taken or kept < KEPT * ink):
            kept, taken = _letter_set_apart(drawn, kept_at, width, outer[3] - outer[1], kept, taken)
        out.append((ink, kept, strokes, taken))
    return out


# a letter whose aligned pixels keep less than this share of its ink is laid on itself to the fraction of a pixel too (_letter_set_apart)
KEPT = 0.85


def _letter_set_apart(drawn: list, kept_at: list[int], width: int, height: int, kept: int, taken: int) -> tuple[int, int]:
    """A letter drawn again a fraction of a pixel from where it shows (each letter is drawn again within 1/devicePixelRatio of its
    place) is set on the pixel grid apart: the ink of a stroke's edge moves into the pixel beside it, and no whole pixel lays it on
    itself. The letter drawn again (`drawn`: index in the box round it, ink, a stroke) is moved by fractions of a pixel within one
    pixel, its ink shared between the pixels it then covers, to where it agrees most with the letter as it shows (`kept_at`, ink per
    pixel of that box, `width` by `height`), and read there as _letters_lost reads it: its ink kept, and its stroke pixels kept under
    TAKEN of their ink. Ink moved is ink kept somewhere beside it; ink a slit or a cut takes is kept nowhere, wherever the letter is
    laid (review codex-64, finding 3). A stroke pixel is read where its own ink went: taken when the pixels it was shared into keep,
    by its shares, under TAKEN of what they were given, so a stroke one pixel wide split in two halves is as much a stroke (review
    codex-65, finding 2: its halves were each fainter than a stroke, and a slit through it was no loss). Never more taken or less kept
    than whole pixels found (`kept`, `taken`)."""
    reference = {at: ink for at, ink, _ in drawn}
    strokes = [at for at, _, stroke in drawn if stroke]
    def spread(at: int, dx: float, dy: float) -> list[tuple[int, float]]:
        # where pixel `at` lands with the letter moved by (dx, dy): the pixels it then covers, each with its share of it
        ix, iy = math.floor(dx), math.floor(dy)
        fx, fy = dx - ix, dy - iy
        x, y = at % width + ix, at // width + iy
        return [((y + oy) * width + x + ox, share) for ox, oy, share in ((0, 0, (1 - fx) * (1 - fy)), (1, 0, fx * (1 - fy)), (0, 1, (1 - fx) * fy), (1, 1, fx * fy))
                if share and 0 <= x + ox < width and 0 <= y + oy < height]
    def laid(dx: float, dy: float) -> dict:
        # the letter moved by (dx, dy): each pixel's ink spread over the four it then covers
        moved = {}
        for at, ink in reference.items():
            for to, share in spread(at, dx, dy):
                moved[to] = moved.get(to, 0) + share * ink
        return moved
    def apart(moved: dict) -> float:
        return sum((ink - kept_at[at]) ** 2 for at, ink in moved.items())
    # half pixels within one, then quarters round the best of them
    best, place = None, (0.0, 0.0)
    halves = [(dx / 2, dy / 2) for dy in range(-2, 3) for dx in range(-2, 3)]
    for candidates in (halves, None):
        for at in candidates or [(place[0] + dx / 4, place[1] + dy / 4) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dx or dy]:
            if abs(at[0]) > 1 or abs(at[1]) > 1:
                continue
            gap = apart(laid(*at))
            if best is None or gap < best:
                best, place = gap, at
    moved = laid(*place)
    kept_there = round(sum(min(ink, kept_at[at]) for at, ink in moved.items()))
    share_kept = {at: min(1.0, kept_at[at] / ink) for at, ink in moved.items() if ink > 0}
    def held(at: int) -> float:  # the share of a stroke pixel's ink kept where it went (of what of it lies in the box)
        went = spread(at, *place)
        return sum(share * share_kept.get(to, 1.0) for to, share in went) / max(1e-9, sum(share for _, share in went)) if went else 1.0
    taken_there = sum(1 for at in strokes if held(at) < TAKEN)
    return max(kept, kept_there), min(taken, taken_there)


def _text_cut(frame: bytes, without: bytes, drawn: dict, texts: list[dict]) -> set[int]:
    """The texts (element indexes) something cuts: ink of their letters as each is drawn again by construction (`drawn`: node index ->
    the picture it is drawn again in) over the frame with every text's glyphs out (Explainer.textReference: no clip, mask, viewport,
    cover or rule of the page reaches it) that the frame as it shows does not keep is ink lost, whatever took it (review codex-63).
    Letter by letter (_letters_lost), so a whole digit cut from a long label is lost, never excused by the rest of the label (review
    codex-56, finding 1: a "0" clipped from "Samples: 100000" was 8.5% of its ink), a decimal point or a comma as much as a digit
    (review codex-58), one faded to half by a mask (review codex-61), and a slit through a stroke (review codex-64, finding 3). A text
    drawn again with no ink at all where its letters are laid out is no reference, and is not measurable, never "nothing lost" (review
    codex-64, finding 1)."""
    shown, bare = _opaque(frame), _opaque(without)
    shown_ink = ImageChops.difference(shown, bare)
    pictures = {}
    cut = set()
    for item in texts:
        if item.get('unmeasured') or not item.get('glyphs') or not isinstance(item.get('element'), int) or item.get('node') not in drawn:
            continue
        key = id(drawn[item['node']])
        if key not in pictures:
            whole = _opaque(drawn[item['node']])
            pictures[key] = (whole, ImageChops.difference(whole, bare))
        letters = _letters_lost(*pictures[key], shown_ink, bare, item['glyphs'])
        if not any(ink for ink, _, _, _ in letters):
            item['unmeasured'] = True
            continue
        strokes, taken = sum(letter[2] for letter in letters), sum(letter[3] for letter in letters)
        # how much of its ink the text as a whole keeps: what dims every letter alike and leaves each pixel some of its ink (an opacity
        # on a group that paints the text's own backdrop as well, drawn again here as the text's alpha over the frame) is how the text
        # shows, read by its contrast; a letter kept markedly dimmer than the rest is faded in part
        whole_kept = min(1.0, sum(kept for _, kept, _, _ in letters) / max(1, sum(ink for ink, _, _, _ in letters)))
        if any(kept < 0.7 * whole_kept * ink for ink, kept, some, _ in letters if ink and some) \
                or any(none >= max(SLIT, 0.3 * some) for _, _, some, none in letters if some) \
                or any(none >= SLIT for _, _, _, none in letters) or taken > max(SLIT, 0.02 * strokes):
            cut.add(item['element'])
    return cut


def _legibility(frame: bytes, texts: list[dict], without: bytes | None = None, alone: dict | None = None,
                cut: set[int] | None = None) -> list[tuple[str, str, str]]:
    """What in one frame is hard to read, as (kind, text, detail): text too close to what is behind it, text a box or the
    card cuts off, text under SMALLEST px, and text drawn over other text. How a text reads is measured by pixels: `without`
    is the same frame taken with every text's glyphs out of the picture (Explainer.textsShown), so what differs inside a
    text's box is its glyphs as they show, each pixel read against the same pixel without it."""
    image = _opaque(frame)
    bare = _opaque(without) if without is not None else None
    lone = {index: _opaque(data) for index, data in (alone or {}).items()}  # a text whose box meets another's, taken out by itself
    found, boxes = [], []
    for item in texts:
        rects = [[value * SCALE for value in rect] for rect in item.get('rects') or []]
        if not rects:
            continue
        text = str(item.get('text', ''))
        if item.get('clipped'):
            found.append(('cut', text, ''))
            continue
        if item.get('covered'):  # what lies over it decides what shows there: no contrast to measure
            found.append(('covered', text, f"under {item['covered']}"))
            continue
        if item.get('effect'):  # a filter or blend mode decides how it looks: no contrast to measure (review codex-46, finding 1)
            found.append(('effect', text, f"under a {item['effect']}"))
            continue
        # something takes part of its letters: a clip, a mask, a viewport, a cover (a line drawn through it is said as that, below)
        if item.get('element') in (cut or ()) and not item.get('crossed'):
            found.append(('cut', text, ''))
            continue
        if item.get('unmeasured'):  # its letters carried to the screen by no map that gives back where they are drawn, or not drawn again
            found.append(('unmeasured', text, ''))  # what is cut from it cannot be told; how it reads still can, below
        if item.get('crossed'):
            found.append(('crossed', text, ''))
        if item.get('collapsed'):
            found.append(('small', text, 'squeezed to 0 px'))
        if item.get('flat') is False:
            found.append(('flat', text, ''))
        if 0 < float(item.get('size') or 0) < SMALLEST:
            found.append(('small', text, f"{float(item['size']):g} px"))
        if item.get('thin'):  # squeezed under a pixel by a transform: said small, nothing more to measure
            continue
        # The part of each line of the text that is inside the frame. A line that begins past the frame's edge has none: it is cut
        # off, and there is nothing to measure (2026-11-30: three renders crashed on such a box, "Coordinate 'lower' is less than
        # 'upper'", in a graph drawn taller than a frame can be). Every line is measured, and the text reads as its worst line.
        against = lone.get(item.get('element'), bare)
        worst, outside = None, False
        for (x, y, width, height), along in _lines(item):
            left, top = max(0, int(x)), max(0, int(y))
            right, bottom = min(image.width, int(x + width + 0.5)), min(image.height, int(y + height + 0.5))
            if right - left < 2 or bottom - top < 2:
                outside = True
                continue
            if against is not None:
                ratio = _glyph_contrast(image.crop((left, top, right, bottom)), against.crop((left, top, right, bottom)), along)
                worst = ratio if worst is None else min(worst, ratio)
        if outside:
            found.append(('cut', text, ''))
            continue
        boxes.append((text, tuple(rects[0])))
        if worst is not None and worst < FAINT:
            found.append(('faint', text, f'{worst:.1f}:1'))
    for index, (text, a) in enumerate(boxes):
        for other, b in boxes[index + 1:]:
            across = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
            down = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
            if across > 0 and down > 0 and across * down > 0.3 * min(a[2] * a[3], b[2] * b[3]) and text != other:
                found.append(('overlap', f'"{text}" and "{other}"', ''))
    return found


def _bare_plots(browser, shown: dict, frame: bytes) -> list[str]:
    """The kit plots in a frame on which no data can be seen: the frame taken again with their data layers out of the picture is the
    same inside each plot's area. Judged by pixels, so whatever hides the data (a style, a clip, a mask, something over it) counts."""
    plots = [plot for plot in shown.get('plots') or [] if not plot.get('gone') and not plot.get('copy')]  # said by _unseen_items
    if not plots:
        return []
    browser.evaluate('Explainer.plotData(false)')
    try:
        without = browser.screenshot(shown['x'], shown['y'], shown['width'], min(shown['height'], TALLEST))
    finally:
        browser.evaluate('Explainer.plotData(true)')
    with Image.open(io.BytesIO(frame)) as a, Image.open(io.BytesIO(without)) as b:
        a, b = a.convert('RGB'), b.convert('RGB')
        sx, sy = a.width / max(1.0, shown['width']), a.height / max(1.0, min(shown['height'], TALLEST))
        bare = []
        for plot in plots:
            # the plot's inside, a pixel in from its edges: a fractional edge shares its pixel with what is outside the plot
            box = (max(0, int((plot['x'] - shown['x']) * sx) + 1), max(0, int((plot['y'] - shown['y']) * sy) + 1),
                   min(a.width, int((plot['x'] - shown['x'] + plot['width']) * sx) - 1), min(a.height, int((plot['y'] - shown['y'] + plot['height']) * sy) - 1))
            if box[2] - box[0] < 1 or box[3] - box[1] < 1:
                continue
            if ImageChops.difference(a.crop(box), b.crop(box)).getbbox() is None:
                bare.append(str(plot.get('name') or 'a plot'))
        return bare


def _mark_batches(parts: list[dict], cell: float = 6.0, most: int = 48) -> list[list[dict]]:
    """Parts laid in batches whose boxes do not meet (on a grid of `cell` px, so near counts as meeting), each part judged in its batch
    by its own box alone. A mark whose reach cannot be told is always a batch of its own. Marks lying more than `most` deep over each
    other are judged with the rest of their item, one batch an item: so many marks over one place show no one of them a person could
    pick out."""
    batches, taken = [], []
    for part in parts:
        if part.get('alone'):  # how far it paints cannot be told: no other mark is judged beside it
            batches.append([part]), taken.append({None})
            continue
        x, y, w, h = part['box']
        cells = {(i, j) for i in range(int(x // cell), int((x + w) // cell) + 1) for j in range(int(y // cell), int((y + h) // cell) + 1)}
        for batch, used in zip(batches, taken):
            if None not in used and not cells & used:
                batch.append(part), used.update(cells)
                break
        else:
            batches.append([part]), taken.append(set(cells))
    # only marks laid in batches past `most` because they meet others that deep go together; a mark judged alone stays alone wherever
    # it falls (review codex-23, finding 2: the 49th and 50th of 50 marks each with a shadow were put together, and one's shadow vouched
    # for the other)
    alone = [batch for batch in batches if batch and batch[0].get('alone')]
    shared = [batch for batch in batches if not (batch and batch[0].get('alone'))]
    rest = {}
    for batch in shared[most:]:
        for part in batch:
            rest.setdefault(part['item'], []).append(part)
    return alone + shared[:most] + list(rest.values())


def _unseen_items(browser, shown: dict, bare: list[str], measurable: bool = True) -> list[str]:
    """The data items (each series, each shape) of the kit plots that are not bare which cannot be seen, or a part of which cannot.
    Every mark is judged by its own pixels: drawn alone (every other mark of the plot hidden) it must change its own box from the plot
    with no mark at all. A sibling never vouches for a mark (reviews codex-20 and codex-21: one circle for its removed neighbour, an
    area's boundary for its hidden fill), data over data is no fault (a line under a thicker one still draws), and a mark gone or moved
    wholly out of the plot is counted. A bar of 0 is not a mark to be seen. Marks under a pixel, and all marks of a plot of more than
    2000, are judged together with their item. A mark must stand out from what is behind it by SEEN, not merely change a pixel."""
    unseen = []
    for plot in shown.get('plots') or []:
        name = str(plot.get('name') or 'a plot')
        if name in bare:
            continue
        if plot.get('gone'):
            unseen.append(f"{name} (the whole plot is hidden or taken off the page after it was drawn)")
            continue
        if plot.get('copy'):
            unseen.append(f"{name} (a copy of a kit plot, which cannot be checked: draw each plot with kit.plot, not cloneNode or innerHTML)")
            continue
        index, area = int(plot['index']), (plot['x'], plot['y'], plot['width'], plot['height'])
        items = plot.get('items') or []
        blank, faint, cut, unmeasured = {}, {}, {}, {}
        parts = [dict(part, item=n) for n, item in enumerate(items) for part in item.get('parts') or []]
        if parts:
            try:
                # every picture as a person sees it: over the page's own ground, so a mark nearly transparent is nearly nothing
                # (review codex-28, finding 1: alpha was dropped, and white at 1% over a transparent card was opaque white)
                page = _colour(browser.evaluate('getComputedStyle(document.documentElement).backgroundColor')) or BACKDROP + (1.0,)
                seen = lambda data: _over(data, tuple(round(v) for v in page[:3]))
                browser.evaluate(f'Explainer.plotMarks({index}, [])')
                b = seen(browser.screenshot(*area))
                ground = _luminance(b)
                batches = _mark_batches(parts)
                for number, batch in enumerate(batches):
                    browser.evaluate(f'Explainer.plotMarks({index}, {json.dumps([part["id"] for part in batch])})')
                    a = seen(browser.screenshot(*area))
                    if a.size != b.size:
                        continue
                    diff = ImageChops.difference(a, b)
                    drawn = _luminance(a)
                    sx, sy = a.size[0] / max(area[2], 1e-9), a.size[1] / max(area[3], 1e-9)
                    for part in batch:
                        # a mark judged alone is the only mark drawn: it is judged over the whole plot, whatever its box says
                        x, y, w, h = area if part.get('alone') else part['box']
                        box = (max(0, math.floor((x - area[0]) * sx)), max(0, math.floor((y - area[1]) * sy)),
                               min(a.size[0], math.ceil((x - area[0] + w) * sx)), min(a.size[1], math.ceil((y - area[1] + h) * sy)))
                        if not (box[2] > box[0] and box[3] > box[1]):
                            continue
                        # seen is seen by a person: somewhere the mark is drawn it stands out from what is behind it by at least
                        # WCAG's contrast for a graphic one must make out (1.4.11, 3:1), as the colours a person sees (reviews
                        # codex-26 and codex-27, finding 1: opacity 0.01, and a near-white line on white, moved pixels and passed)
                        if diff.crop(box).getbbox() is None:
                            blank[part['item']] = blank.get(part['item'], 0) + part.get('together', 1)
                            part['runs'] = None  # nothing of it seen: said so, not measured again
                        elif _strongest_contrast(drawn, ground, box) < SEEN:
                            faint[part['item']] = faint.get(part['item'], 0) + part.get('together', 1)
                            part['runs'] = None  # too faint wherever it is drawn: said so, not measured again
                        if part.get('unmeasured'):
                            unmeasured[part['item']] = unmeasured.get(part['item'], 0) + part.get('together', 1)
            finally:
                browser.evaluate(f'Explainer.plotMarks({index}, null)')
            # Every mark, whatever is done to it, is read against its own reference, made by construction and not by taking things away:
            # the mark drawn again on a stage of its own over the page (Explainer.plotReference), its geometry and computed paint placed
            # by its own screen matrix, cut by nothing but the clip the kit means for it. No clip, mask, filter, opacity, viewport, cover
            # or stylesheet rule of the page exists there (review codex-63). Its ink there, a stretch of its course at a time, must show
            # in the frame as composed: the frame with the mark against the same frame without it. Ink that does not show, or shows too
            # faint to read (_ink_gone), is hidden, whatever hid it. Declared exceptions, not omissions: where another mark of the plot's
            # data is drawn (data over data), and the kit's own furniture (axes, grid, legend, the labels it places, all clear of the
            # data or under it, and checked on their own), which is out of the composed frame for this reading; a label the kit places
            # for the data is drawn with its halo in its own colour, so its halo over a mark is data over data too.
            # The pictures are of all of each mark's meant reach in the figure, not the plot's area: a dot the kit draws whole on the
            # plot's edge is as much its own above the edge as below (review codex-61, finding 2).
            # (`measurable` false: the page reaches every stage, and is said so once for the frame, _stage_reached)
            measured = [number for number, batch in enumerate(batches) if any(part.get('runs') for part in batch)] if parts and measurable else []
            if measured:
                card = (shown['x'], shown['y'], shown['x'] + shown['width'], shown['y'] + min(shown['height'], TALLEST))
                reach = [area[0], area[1], area[0] + area[2], area[1] + area[3]]
                for number in measured:
                    for part in batches[number]:
                        corners = [corner for run in part.get('runs') or [] for piece in run for corner in piece]
                        if corners:
                            reach = [min(reach[0], *(x for x, _ in corners)), min(reach[1], *(y for _, y in corners)),
                                     max(reach[2], *(x for x, _ in corners)), max(reach[3], *(y for _, y in corners))]
                left, top = max(card[0], math.floor(reach[0]) - 2), max(card[1], math.floor(reach[1]) - 2)
                region = (left, top, min(card[2], math.ceil(reach[2]) + 2) - left, min(card[3], math.ceil(reach[3]) + 2) - top)
                ids = {number: json.dumps([part['id'] for part in batches[number]]) for number in measured}
                pictures = {}
                try:
                    browser.evaluate(f'Explainer.plotFurniture({index}, false)')
                    browser.evaluate(f'Explainer.plotMarks({index}, [])')
                    pictures['none'] = seen(browser.screenshot(*region))
                    for number in measured:
                        browser.evaluate(f'Explainer.plotMarks({index}, {ids[number]}, true)')
                        pictures['without', number] = seen(browser.screenshot(*region))
                    browser.evaluate(f'Explainer.plotMarks({index}, null)')
                    pictures['all'] = seen(browser.screenshot(*region))
                finally:
                    browser.evaluate(f'Explainer.plotMarks({index}, null)')
                    browser.evaluate(f'Explainer.plotFurniture({index}, true)')
                failed = set()
                try:
                    browser.evaluate(f'Explainer.plotReference({index}, [])')
                    pictures['reference'] = seen(browser.screenshot(*region))
                    for number in measured:
                        failed.update(browser.evaluate(f'Explainer.plotReference({index}, {ids[number]})') or [])
                        pictures['alone', number] = seen(browser.screenshot(*region))
                finally:
                    browser.evaluate(f'Explainer.plotReference({index}, null)')
                composed, nothing, reference = pictures['all'], pictures['none'], pictures['reference']
                sx, sy = composed.size[0] / max(region[2], 1e-9), composed.size[1] / max(region[3], 1e-9)
                for number in measured:
                    alone, without = pictures['alone', number], pictures['without', number]
                    if len({image.size for image in (composed, nothing, reference, alone, without)}) != 1:
                        continue
                    for part in (part for part in batches[number] if part.get('runs')):
                        if part['id'] in failed:  # could not be drawn again where it is drawn: not measurable, never passed
                            unmeasured[part['item']] = unmeasured.get(part['item'], 0) + part.get('together', 1)
                            continue
                        x, y, w, h = part.get('bounds') or area
                        bounds = ((x - region[0]) * sx, (y - region[1]) * sy, (x + w - region[0]) * sx, (y + h - region[1]) * sy)
                        # drawn again with no ink where it is laid out: no reference, so not measurable, never "nothing lost" (review
                        # codex-64, finding 1)
                        inside = (max(0, int(bounds[0]) - 1), max(0, int(bounds[1]) - 1), min(alone.width, int(bounds[2]) + 2), min(alone.height, int(bounds[3]) + 2))
                        if inside[2] <= inside[0] or inside[3] <= inside[1] or ImageChops.difference(alone.crop(inside), reference.crop(inside)).getbbox() is None:
                            unmeasured[part['item']] = unmeasured.get(part['item'], 0) + part.get('together', 1)
                            continue
                        if any(_lost_locally(*_pieces_ink(alone, reference, composed, without, run, region[:2], (sx, sy), bounds, SEEN, (without, nothing)), COURSE)
                               for run in part['runs']):
                            cut[part['item']] = cut.get(part['item'], 0) + part.get('together', 1)
        for n, item in enumerate(items):
            said, total = f"{name}: {item['name']}", int(item.get('marks') or 0)
            why = []
            if item.get('missing'):
                why.append(f"{item['missing']} of its {total} marks drawn nowhere")
            if item.get('outside'):
                why.append(f"{item['outside']} of its {total} marks moved out of the plot")
            if blank.get(n):
                why.append(f"{blank[n]} of its {total} marks cannot be seen")
            if faint.get(n):
                why.append(f"{faint[n]} of its {total} marks too faint to make out")
            if cut.get(n):
                why.append(f"{cut[n]} of its {total} marks hidden in part (clipped, masked, covered or faded)")
            if unmeasured.get(n):
                why.append(f"{unmeasured[n]} of its {total} marks cannot be measured as drawn (a marker, pattern, gradient or <use> of the module's, or a 3D transform)")
            if why:
                unseen.append(f"{said} ({'; '.join(why)})")
    return unseen


def _glyph_contrast(shown: Image.Image, without: Image.Image, along: str | None = None) -> float:
    """How a text reads, from its box in the frame and the same box with its glyphs taken out. Each pixel the glyphs changed is read
    against what is seen around the letters (the commonest colour of the box's unchanged pixels) and against the same pixel without
    them, and counts as the lesser: a glyph's own paint that hides a line under it is no ink that reads. Along the way the text runs
    (`along`, from where its first and last letters are drawn; a single letter is read both ways and as the better), each line of
    pixels across it reads as its strongest pixel, and the text as the contrast a quarter of those lines reach: letters reach their
    full contrast in their cores along most of a line of text, while a sliver, a few specks or letters painted over show along almost
    none of it (1:1). Measured as it shows, whatever composited it (review codex-48 to 54)."""
    # (each pixel read once, and the two ways along read from the same readings)
    width, height = shown.size
    a, b = list(shown.getdata()), list(without.getdata())
    lit = [0.2126 * _LINEAR[p[0]] + 0.7152 * _LINEAR[p[1]] + 0.0722 * _LINEAR[p[2]] for p in a]
    ink = [abs(p[0] - q[0]) > 6 or abs(p[1] - q[1]) > 6 or abs(p[2] - q[2]) > 6 for p, q in zip(a, b)]
    around = {}
    for index, p in enumerate(a):
        if not ink[index]:
            around[p[:3]] = around.get(p[:3], 0) + 1
    ground = max(around, key=around.get) if around else None
    lit_ground = 0.2126 * _LINEAR[ground[0]] + 0.7152 * _LINEAR[ground[1]] + 0.0722 * _LINEAR[ground[2]] if ground else None
    reads = [1.0] * len(a)
    for index, q in enumerate(b):
        if ink[index]:
            one, two = lit[index], 0.2126 * _LINEAR[q[0]] + 0.7152 * _LINEAR[q[1]] + 0.0722 * _LINEAR[q[2]]
            reads[index] = min((max(one, two) + 0.05) / (min(one, two) + 0.05),
                               (max(one, lit_ground) + 0.05) / (min(one, lit_ground) + 0.05) if ground else 99.0)
    best = 1.0
    for way in ((along,) if along else ('x', 'y')):
        if way == 'x':
            lines = [max([1.0] + reads[x::width]) for x in range(width)]
        else:
            lines = [max([1.0] + reads[y * width:(y + 1) * width]) for y in range(height)]
        if not lines:
            continue
        lines.sort(reverse=True)
        best = max(best, lines[int(len(lines) * 0.25)])
    return best


def _legibility_lines(found: list[tuple[str, str, str, str]]) -> list[str]:
    """One line per kind of problem, with up to three places: (kind, text, detail, where)."""
    heads = {
        'covered': 'Text hidden under something drawn over it (move one of them)',
        'crossed': 'Text with a line drawn through it (end the line at the edge of the text, or move one of them)',
        'box-cut': 'A box or shape cut off by the edge of the frame (move it in, or make it smaller)',
        'bare': 'A plot where nothing is drawn: no series or shape of it can be seen (give it data, or leave the plot out of this step)',
        'unseen': 'A series or shape of a plot that cannot be seen (hidden, clipped or covered): show it, or leave it out of the data for this step',
        'sparse': "Drawn small, most of the frame empty (a person sees the frame at the terminal's width: draw it larger to fill it)",
        'faint': f'Text hard to read against what is behind it (contrast under {FAINT:g}:1)',
        'cut': 'Text cut off in part (by its box, the edge of the frame, a clip, a mask, a viewport or something drawn over it)',
        'small': f'Text under {SMALLEST} px, small in the terminal',
        'flat': 'Text drawn under a 3D transform or a perspective, whose size on the screen cannot be told (draw it flat)',
        'unmeasured': 'Text whose letters cannot be measured where they are drawn, so what is cut from them cannot be told (draw it without the 3D transform or perspective around it, along no text path, in plain colours)',
        'effect': 'Text drawn under a filter or a blend mode, whose look on the screen cannot be told from its colour (draw it without one)',
        'overlap': 'Text drawn over other text',
        'stage': "The page reaches what is drawn over it, so what is cut from its texts and marks cannot be measured (take the clip, mask, filter, opacity or blend off the page's root element)",
    }
    lines = []
    # The faintest first: a contrast is "1.2:1".
    ordered = sorted(found, key=lambda item: float(item[2].split(':')[0]) if item[0] == 'faint' else 0)
    for kind, head in heads.items():
        seen = {}
        for item_kind, text, detail, where in ordered:
            if item_kind == kind and text not in seen:
                seen[text] = (f'{where} ({detail})' if kind in ('sparse', 'stage') else
                              f'{text if kind in ("overlap", "box-cut", "bare", "unseen") else json.dumps(text, ensure_ascii=False)}{" " + detail if detail else ""} ({where})')
        if seen:
            listed = list(seen.values())
            lines.append(f'{head}: {"; ".join(listed[:3])}{f"; and {len(listed) - 3} more" if len(listed) > 3 else ""}')
    return lines


def _review(frames: list[dict], variants: int, animation: bool) -> dict:
    """What the author is shown to judge the result. Every different frame at the size it was rendered, under the step
    and options it shows (a frame that is the same in several places once, naming them), while REVIEW_PIXELS last.
    When they do not all fit, or for an animation (its frames differ a little each), one sheet of every different frame
    small comes first, and the files of the frames not shown large are named so they can be read."""
    import hashlib
    groups: dict[str, list[dict]] = {}
    for frame in frames:
        groups.setdefault(hashlib.sha256(frame['data']).hexdigest(), []).append(frame)
    # Step by step, each step's options side by side: what differs between the options is seen together.
    distinct = sorted(groups.values(), key=lambda places: (places[0]['step'], places[0]['variant']))

    def label(places: list[dict]) -> str:
        first = places[0]
        step = f"step {first['step'] + 1}/{first['steps']}"
        if variants > 1 and len(places) == variants and all(place['step'] == first['step'] for place in places):
            return f'{step} · the same for every option'
        named = [f"{place['options']} · {place['step'] + 1}/{place['steps']}" if place['options'] else f"step {place['step'] + 1}/{place['steps']}" for place in places]
        return ' = '.join(named[:2]) + (f' (and {len(named) - 2} more)' if len(named) > 2 else '')

    if animation:
        # First, middle and last frame large: the motion is on the sheet.
        large = sorted({0, len(distinct) // 2, len(distinct) - 1})
    else:
        large, used = [], 0
        for index, places in enumerate(distinct):
            with Image.open(io.BytesIO(places[0]['data'])) as image:
                pixels = image.width * (image.height + 40)
            if large and used + pixels > REVIEW_PIXELS:
                break
            large.append(index)
            used += pixels
    small = animation or len(large) < len(distinct)
    return {
        'pictures': [_labelled(label(distinct[index]), distinct[index][0]['data']) for index in large],
        'labels': [label(distinct[index]) for index in large],
        'sheet': _sheet([(label(places), places[0]['data']) for places in distinct]) if small else None,
        'different': len(distinct),
        'shown_large': len(large),
        'not_large': [{'file': places[0]['file'], 'label': label(places)} for index, places in enumerate(distinct) if index not in large],
    }


def render(session: str, title: str | None = None, source: str | None = None, module: str | None = None, data=None,
           save_as: str | None = None, about: str | None = None, theme: str = 'dark', name: str | None = None, still=None) -> dict:
    if theme not in ('dark', 'light'):
        raise FigureError(f'theme is "dark" (the terminal\'s look, the default) or "light" (white, for a document, a slide or a paper), not {theme!r}.')
    try:
        return _render(session, title, source, module, data, save_as, about, theme, name, still=still)
    except _Repaired as repaired:
        # A library module is never rewritten: the repaired one renders as a module of the call's own.
        made = _render(session, title, repaired.source, None, data, save_as, about, theme, name or module, fixed_quotes=False, still=still)
        shown = ', '.join(repaired.said[:4]) + (f' and {len(repaired.said) - 4} more' if len(repaired.said) > 4 else '')
        made['repaired'] = [f'Quotation marks inside strings were written as straight quotes, which end a string: they were made curly ({shown}). '
                            'Write 「」 or “” for quotation marks inside text, or escape them (\\").']
        return made


def _render(session: str, title: str | None, source: str | None, module: str | None, data, save_as: str | None,
            about: str | None, theme: str, name: str | None, fixed_quotes: bool = True, still=None) -> dict:
    meta: dict = {}
    if isinstance(data, str) and data.strip()[:1] in ('{', '['):
        # A model sends nested JSON as a string (seen: array-steps got its variants as one string, drew one empty
        # frame, and the call read as a success): the JSON it holds is what was meant.
        try:
            data = json.loads(data)
        except ValueError as error:
            raise FigureError(f'data is a string that starts like JSON but does not parse ({error}); send data as the JSON itself.')
    if module:
        if source:
            raise FigureError('Give html (a new module) or module (one from the library), not both.')
        source, meta = _load_module(module)
        title = title or meta.get('title')
        if data is None:
            data = meta.get('data')
    if not source or not source.strip():
        raise FigureError('html is empty: write the module (markup, styles and one script that calls Explainer.define).')
    if len(source) > MAX_SOURCE:
        raise FigureError(f'The module is larger than {MAX_SOURCE // 1000} kB; an explainer is one small page.')
    if not (title or '').strip():
        # A retry that left the title out means the title of the explainer it retries.
        title = next((entry.get('title') for entry in reversed(store.history(session)) if entry.get('kind') == 'explainer' and entry.get('title')), None) or 'Explainer'

    if 'Explainer.define' not in source:
        raise FigureError('The module never calls Explainer.define({ controls, steps, render }); without it there is nothing to step through.')
    source, closing_notes = _closed(source)
    if save_as:
        _module_name(save_as)
        if (KIT / 'modules' / _module_name(save_as) / 'module.html').is_file():
            # The library is read first: a saved module of that name would hide the kit's own for good.
            raise FigureError(f'"{save_as}" is the name of a module that comes with the kit; save yours under another name.')
    title = title.strip()[:120]

    folder = store.new_path(session, name or save_as or module or title, 'explainer', 'explainer', folder=True)
    work = folder.with_name(f'.{folder.name}.tmp')
    shutil.rmtree(work, ignore_errors=True)
    (work / 'frames').mkdir(parents=True)
    # Every call draws its frames: what a figure shows and what is found wrong with it are always of this render (2026-12-15, reviews
    # codex-1 and codex-2: a cache of frames could not show that a reused figure is what a fresh one would be, without pinning the clock,
    # chance, fonts and every other input of the page; it was taken out).
    try:
        document = page(title, source, data, theme)
        (work / 'index.html').write_text(document, encoding='utf-8')
        made = _frames(work, document, source, closing_notes, fixed_quotes)
        (work / 'module.html').write_text(source, encoding='utf-8')
        described, problems, manifest_variants, sheet, total = made
        step = _still_step(manifest_variants, still) if still not in (None, False) else None
        manifest = {'kind': 'opencode.explainer/v1', 'title': title, 'html': 'index.html', 'scale': SCALE, 'theme': theme,
                    **({'badge': str(described['badge'])[:80]} if described.get('badge') else {}),
                    # An animation plays by itself in the terminal, at its pace.
                    **({'autoplay': True, 'interval': described['play']} if described.get('play') else {}),
                    'controls': described['controls'], 'variants': manifest_variants}
        (work / 'explainer.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
        work.rename(folder)  # onto the reserved, still empty folder
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        store.discard(folder)
        raise
    # The terminal tells an explainer from a picture by the manifest's name.
    manifest_path = folder / f'{folder.name}.explainer.json'
    (folder / 'explainer.json').rename(manifest_path)
    saved = None
    if save_as:
        target = library() / save_as
        target.mkdir(parents=True, exist_ok=True)
        (target / 'module.html').write_text(source, encoding='utf-8')
        (target / 'module.json').write_text(json.dumps({'title': title, 'about': (about or meta.get('about') or '')[:400], 'data': data}, ensure_ascii=False, indent=1), encoding='utf-8')
        saved = save_as
    # what was found wrong goes with the record, so a later listing does not offer it for the answer (review codex-7, finding 1)
    picture = _still(session, folder, manifest_variants, step, name or save_as or module or title, len(problems)) if step is not None else None
    store.record(session, manifest_path, 'explainer', title=title, module=module, saved_as=saved, frames=total, theme=theme,
                 still=picture and Path(picture).name, faults=len(problems) or None)
    # every picture of a render carries its verdict: found wrong, its frames and sheets too, whichever is taken out of the folder;
    # found right, the same bytes found wrong in an earlier render are cleared
    for png in folder.rglob('*.png'):
        store.mark_faulty(png, len(problems))
    review = _review([{**item, 'file': str(folder / item['file'])} for item in sheet], len(manifest_variants), bool(described.get('play')))
    return {'path': str(manifest_path), 'page': str(folder / 'index.html'), 'title': title, 'frames': total, 'play': described.get('play'),
            'variants': [{'options': _label(variant['values'], described['controls']), 'steps': [step.get('caption', '') for step in variant['steps']]} for variant in manifest_variants],
            'problems': problems, 'saved_as': saved, 'review': review, 'theme': theme, 'still': picture}


def _frames(work: Path, document: str, source: str, closing_notes: list[str], fixed_quotes: bool):
    """Every step of every option combination drawn to a frame in `work/frames`, and what a person would see wrong in
    them: (described, problems, variants for the manifest, the sheet's entries, frame count)."""
    with Browser(WIDTH, HEIGHT, SCALE) as browser:
        browser.open(work / 'index.html')
        try:
            described = browser.evaluate('Explainer.describe()')
        except FigureError as error:
            # A script that does not parse never runs, and the page only knows Explainer.define was not called.
            syntax = _syntax_errors(browser, source) if 'never called Explainer.define' in str(error) else []
            problems = _module_lines(browser.problems(), document, source)
            if syntax and fixed_quotes:
                repaired, said = _straight_quotes(source)
                if said and repaired != source and not _syntax_errors(browser, repaired):
                    raise _Repaired(repaired, said)
            if syntax:
                cut = closing_notes and 'end of input' in syntax[-1]
                hint = ['The module stops in the middle of its script: it was cut off. Send it again complete; a shorter one (kit.grid, kit.graph) is less likely to be cut.'] if cut else []
                if re.search(r'["\'][\u3000-\u9fff\uff00-\uffef]|[\u3000-\u9fff\uff00-\uffef]["\']', syntax[0]):
                    hint.append('A straight quote (" or \') inside a string of the same quote ends it: write 「」 or “” for quotation marks inside text, or escape them.')
                raise FigureError('\n'.join([f'The module does not parse: {syntax[0]}', *syntax[1:], *hint, *problems]))
            raise FigureError('\n'.join([str(error) + _module_line(document, source, error.line), *problems]))
        variants = described['variants']
        total = sum(variant['steps'] for variant in variants)
        if len(variants) > MAX_VARIANTS or total > MAX_FRAMES or any(variant['steps'] > MAX_STEPS for variant in variants):
            raise FigureError(f'{len(variants)} option combinations with {total} steps in all is too much to step through: '
                              f'at most {MAX_VARIANTS} combinations, {MAX_STEPS} steps each, {MAX_FRAMES} frames together.')
        # First pass: how tall the tallest step is. Second pass: every frame at that height.
        heights = []
        for variant in variants:
            for step in range(variant['steps']):
                try:
                    heights.append(browser.evaluate(f'Explainer.show({json.dumps(variant["values"])}, {step})')['height'])
                except FigureError as error:
                    label = _label(variant['values'], described['controls'])
                    raise FigureError(f'Step {step + 1}{" (" + label + ")" if label else ""}: {error}{_module_line(document, source, error.line)}{_step_context(step, variant)}')
        # A step taller than a frame can be was cut at the frame's end without a word: what stood below was gone (and its
        # texts crashed the legibility check). It is refused, with its size and what makes it fit.
        for index, value in enumerate(heights):
            if value > TALLEST:
                raise FigureError(f'Step {index + 1} is {int(value)} px tall; a step can be at most {TALLEST} px (about four screens). '
                                  'Draw less in one step and add steps, lay a chain out left to right (direction "LR"), or give a diagram '
                                  'its own smaller size: a drawing is never stretched to the stage\'s width.')
        tallest = int(max(heights) + 0.5)
        manifest_variants, sheet, unreadable = [], [], []
        store.progress(f"rendering {total} frame{'s' if total != 1 else ''}")
        done = 0
        for v_index, variant in enumerate(variants):
            steps = []
            for step in range(variant['steps']):
                try:
                    shown = browser.evaluate(f'Explainer.show({json.dumps(variant["values"])}, {step}, {tallest})')
                except FigureError as error:
                    label = _label(variant['values'], described['controls'])
                    raise FigureError(f'Step {step + 1}{" (" + label + ")" if label else ""}: {error}{_module_line(document, source, error.line)}{_step_context(step, variant)}')
                done += 1
                if done % 6 == 0 and done < total:
                    store.progress(f'rendered {done} of {total} frames')
                if shown['width'] < 8 or shown['height'] < 8 or shown.get('empty'):
                    label = _label(variant['values'], described['controls'])
                    raise FigureError(f'Step {step + 1}{" (" + label + ")" if label else ""}: render() left the stage empty; append what you build to the '
                                      'stage it is given (stage.append(...) or kit.grid(stage, ...)).')
                frame = browser.screenshot(shown['x'], shown['y'], shown['width'], min(shown['height'], TALLEST))
                file = f'frames/v{v_index}-s{step:02d}.png'
                (work / file).write_bytes(frame)
                where = ' · '.join(part for part in (_label(variant['values'], described['controls']), f'step {step + 1}/{variant["steps"]}') if part)
                browser.evaluate('Explainer.textsShown(false)')
                try:
                    glyphless = browser.screenshot(shown['x'], shown['y'], shown['width'], min(shown['height'], TALLEST))
                finally:
                    browser.evaluate('Explainer.textsShown(true)')
                alone = {}
                for index in _meeting_texts(shown.get('texts') or []):
                    browser.evaluate(f'Explainer.textsShown(false, {index})')
                    try:
                        alone[index] = browser.screenshot(shown['x'], shown['y'], shown['width'], min(shown['height'], TALLEST))
                    finally:
                        browser.evaluate(f'Explainer.textsShown(true, {index})')
                cut = set()
                texts = shown.get('texts') or []
                reached = _stage_reached(browser, shown, frame) if texts or shown.get('plots') else None
                if reached:
                    unreadable.append(('stage', reached, reached, where))
                batches = _text_batches(texts) if not reached else []
                if batches:
                    drawn = {}
                    try:
                        for batch in batches:
                            failed = set(browser.evaluate(f'Explainer.textReference({json.dumps(batch)})') or [])
                            picture = browser.screenshot(shown['x'], shown['y'], shown['width'], min(shown['height'], TALLEST))
                            for node in batch:
                                drawn[node] = picture
                            for item in texts:
                                if item.get('node') in failed:
                                    item['unmeasured'] = True
                    finally:
                        browser.evaluate('Explainer.textReference(null)')
                    cut = _text_cut(frame, glyphless, drawn, texts)
                unreadable += [(kind, text, detail, where) for kind, text, detail in _legibility(frame, shown.get('texts') or [], glyphless, alone, cut)]
                unreadable += [('box-cut', str(name), '', where) for name in shown.get('cut') or []]
                bare = _bare_plots(browser, shown, frame)
                unreadable += [('bare', name, '', where) for name in bare]
                unreadable += [('unseen', name, '', where) for name in _unseen_items(browser, shown, bare, not reached)]
                if shown['height'] >= SPARSE_FRAME and (share := _used(frame)) < SPARSE:
                    unreadable.append(('sparse', where, f'{share:.0%} of it drawn', where))
                caption = str(shown.get('caption') or '').strip()
                steps.append({'frame': file, **({'caption': caption[:2000]} if caption else {})})
                sheet.append({'options': _label(variant['values'], described['controls']), 'step': step, 'steps': variant['steps'],
                              'variant': v_index, 'data': frame, 'file': file})
            manifest_variants.append({'values': variant['values'], 'steps': steps})
        problems = (closing_notes + _module_lines(browser.problems(), document, source) + _drawn_little([item['data'] for item in sheet])
                    + _legibility_lines(unreadable))
    return described, problems, manifest_variants, sheet, total


# colours a stage is filled with to see that nothing of the page reaches it (_stage_reached): the first not in the frame is used
CALIBRATION = ((0, 254, 2), (254, 0, 253), (3, 1, 254), (251, 253, 0), (1, 127, 255))


def _stage_reached(browser, shown: dict, frame: bytes) -> str | None:
    """Whether something of the page reaches what is drawn on a reference stage (Explainer.plotReference, textReference), and what:
    a stage filled with one colour, absent from the frame, must come back that colour at every pixel of the frame. A clip with a hole,
    a mask, a filter, an opacity or a blend on the root (which every stage is placed under), or anything drawn over all of it, shows
    there as another colour, and every reference drawn on such a stage would lose with the page what the page loses (review codex-64,
    finding 2). None when nothing does."""
    picture = Image.open(io.BytesIO(frame)).convert('RGB')
    def present(colour) -> bool:  # whether some pixel of the frame is that colour: the least of its largest channel apart is 0
        red, green, blue = ImageChops.difference(picture, Image.new('RGB', picture.size, colour)).split()
        return ImageChops.lighter(red, ImageChops.lighter(green, blue)).getextrema()[0] == 0
    colour = next((one for one in CALIBRATION if not present(one)), None)
    if colour is None:
        # every one of them is in the frame: a colour that is not, found among all (a frame has fewer pixels than there are colours, so
        # one always is). A colour the frame has could be what covers the stage, and the stage would come back as drawn under it
        # (review codex-66, finding 2: a dialog of the first colour over a digit, with all five in the frame, passed)
        had = {rgb for _, rgb in picture.getcolors(picture.width * picture.height)}
        colour = next(rgb for rgb in ((n >> 16, (n >> 8) & 255, n & 255) for n in ((i * 2654435761) % (1 << 24) for i in range(1 << 24))) if rgb not in had)
    try:
        browser.evaluate(f'Explainer.referenceCalibrate("rgb{colour}")')
        height = min(shown['height'], TALLEST)
        shot = Image.open(io.BytesIO(browser.screenshot(shown['x'], shown['y'], shown['width'], height))).convert('RGBA')
    finally:
        browser.evaluate('Explainer.referenceCalibrate(null)')
    # the whole device pixels of the frame: a frame ending half way down a device pixel (1147 px at 1.5) is taken a row further, part
    # of which the page, and every stage, does not reach
    shot = shot.crop((0, 0, min(shot.width, int(shown['width'] * SCALE + 1e-6)), min(shot.height, int(height * SCALE + 1e-6))))
    if ImageChops.difference(shot, Image.new('RGBA', shot.size, (*colour, 255))).getbbox(alpha_only=False) is not None:
        return 'a stage drawn over it does not come back as drawn'
    return None


def _still_step(variants: list[dict], still) -> int:
    """Which step of the first option combination `still` names (counted from 1; true is the last), as an index. Asked before anything
    of the call is kept: a wrong one leaves the library and the session as they were (review codex-3, finding 8)."""
    steps = variants[0]['steps']
    if still is True:
        return len(steps) - 1
    try:
        index = int(still) - 1
    except (TypeError, ValueError):
        raise FigureError(f'still is true (the last step) or a step number from 1 to {len(steps)}, not {still!r}.')
    if isinstance(still, float) and still != int(still) or not 0 <= index < len(steps):
        raise FigureError(f'still is step {still}, but the first option combination has {len(steps)} step{"s" if len(steps) != 1 else ""}: give a number from 1 to {len(steps)}.')
    return index


def _still(session: str, folder: Path, variants: list[dict], index: int, name: str, faults: int = 0) -> str:
    """One frame as a picture of its own, for a document, a slide or a report: the first option combination at the step `index`."""
    steps = variants[0]['steps']
    out = store.new_path(session, f'{name}-still' if name else 'still', 'png', 'still')
    store.write_atomic(out, (folder / steps[index]['frame']).read_bytes())
    store.record(session, out, 'still', source=folder.name, step=index + 1, faults=faults or None)
    return str(out)
