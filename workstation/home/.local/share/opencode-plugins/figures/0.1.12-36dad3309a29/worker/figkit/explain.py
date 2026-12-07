"""A stepped explainer: a small self-contained page an agent writes, turned into frames the terminal can step through.

The agent writes a module: markup, styles and one script that calls `Explainer.define({ controls, steps, render })`
(worker/kit/explainer.js). This wraps it into one HTML file with the kit inlined, renders every step of every
combination of options in a headless Chrome that has no network, and writes beside the frames a manifest the
terminal reads (`*.explainer.json`). The page itself is what opens in the browser: the same module, live.

Modules can be kept in a library by name and rendered again with other data (`window.EXPLAINER_DATA`).
"""
from __future__ import annotations

import html, io, json, re, shutil
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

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


def _legibility(frame: bytes, texts: list[dict]) -> list[tuple[str, str, str]]:
    """What in one frame is hard to read, as (kind, text, detail): text whose colour is too close to the plain colour
    behind it (measured in the frame, so a chip, a node or a shaded box counts), text a box or the card cuts off,
    text under SMALLEST px, and text drawn over other text."""
    image = _opaque(frame)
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
        if item.get('crossed'):
            found.append(('crossed', text, ''))
        if 0 < float(item.get('size') or 0) < SMALLEST:
            found.append(('small', text, f"{float(item['size']):g} px"))
        x, y, width, height = rects[0]
        # The part of the text that is inside the frame. A text that begins past the frame's edge has none: it is cut off,
        # and there is nothing to measure (2026-11-30: three renders crashed on such a box, "Coordinate 'lower' is less
        # than 'upper'", in a graph drawn taller than a frame can be).
        left, top = max(0, int(x)), max(0, int(y))
        right, bottom = min(image.width, int(x + width + 0.5)), min(image.height, int(y + height + 0.5))
        if right - left < 2 or bottom - top < 2:
            found.append(('cut', text, ''))
            continue
        boxes.append((text, (x, y, width, height)))
        colour = _colour(item.get('color'))
        crop = image.crop((left, top, right, bottom))
        if not colour:
            continue
        count, background = max(crop.getcolors(crop.width * crop.height), key=lambda entry: entry[0])
        if count < 0.4 * crop.width * crop.height:
            continue  # no plain colour behind it (a picture, a gradient): nothing to measure against
        alpha = colour[3] * float(item.get('alpha', 1))
        ink = tuple(value * alpha + under * (1 - alpha) for value, under in zip(colour[:3], background))
        ratio = _contrast(ink, background)
        if ratio < FAINT:
            found.append(('faint', text, f'{ratio:.1f}:1'))
    for index, (text, a) in enumerate(boxes):
        for other, b in boxes[index + 1:]:
            across = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
            down = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
            if across > 0 and down > 0 and across * down > 0.3 * min(a[2] * a[3], b[2] * b[3]) and text != other:
                found.append(('overlap', f'"{text}" and "{other}"', ''))
    return found


def _legibility_lines(found: list[tuple[str, str, str, str]]) -> list[str]:
    """One line per kind of problem, with up to three places: (kind, text, detail, where)."""
    heads = {
        'covered': 'Text hidden under something drawn over it (move one of them)',
        'crossed': 'Text with a line drawn through it (end the line at the edge of the text, or move one of them)',
        'box-cut': 'A box or shape cut off by the edge of the frame (move it in, or make it smaller)',
        'sparse': "Drawn small, most of the frame empty (a person sees the frame at the terminal's width: draw it larger to fill it)",
        'faint': f'Text hard to read against what is behind it (contrast under {FAINT:g}:1)',
        'cut': 'Text cut off by its box or the edge of the frame',
        'small': f'Text under {SMALLEST} px, small in the terminal',
        'overlap': 'Text drawn over other text',
    }
    lines = []
    # The faintest first: a contrast is "1.2:1".
    ordered = sorted(found, key=lambda item: float(item[2].split(':')[0]) if item[0] == 'faint' else 0)
    for kind, head in heads.items():
        seen = {}
        for item_kind, text, detail, where in ordered:
            if item_kind == kind and text not in seen:
                seen[text] = (f'{where} ({detail})' if kind == 'sparse' else
                              f'{text if kind in ("overlap", "box-cut") else json.dumps(text, ensure_ascii=False)}{" " + detail if detail else ""} ({where})')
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
           save_as: str | None = None, about: str | None = None, theme: str = 'dark', name: str | None = None) -> dict:
    try:
        return _render(session, title, source, module, data, save_as, about, theme, name)
    except _Repaired as repaired:
        # A library module is never rewritten: the repaired one renders as a module of the call's own.
        made = _render(session, title, repaired.source, None, data, save_as, about, theme, name or module, fixed_quotes=False)
        shown = ', '.join(repaired.said[:4]) + (f' and {len(repaired.said) - 4} more' if len(repaired.said) > 4 else '')
        made['repaired'] = [f'Quotation marks inside strings were written as straight quotes, which end a string: they were made curly ({shown}). '
                            'Write 「」 or “” for quotation marks inside text, or escape them (\\").']
        return made


def _render(session: str, title: str | None, source: str | None, module: str | None, data, save_as: str | None,
            about: str | None, theme: str, name: str | None, fixed_quotes: bool = True) -> dict:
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
    try:
        document = page(title, source, data, theme)
        (work / 'index.html').write_text(document, encoding='utf-8')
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
                    unreadable += [(kind, text, detail, where) for kind, text, detail in _legibility(frame, shown.get('texts') or [])]
                    unreadable += [('box-cut', str(name), '', where) for name in shown.get('cut') or []]
                    if shown['height'] >= SPARSE_FRAME and (share := _used(frame)) < SPARSE:
                        unreadable.append(('sparse', where, f'{share:.0%} of it drawn', where))
                    caption = str(shown.get('caption') or '').strip()
                    steps.append({'frame': file, **({'caption': caption[:2000]} if caption else {})})
                    sheet.append({'options': _label(variant['values'], described['controls']), 'step': step, 'steps': variant['steps'],
                                  'variant': v_index, 'data': frame, 'file': file})
                manifest_variants.append({'values': variant['values'], 'steps': steps})
            problems = (closing_notes + _module_lines(browser.problems(), document, source) + _drawn_little([item['data'] for item in sheet])
                        + _legibility_lines(unreadable))
        manifest = {'kind': 'opencode.explainer/v1', 'title': title, 'html': 'index.html', 'scale': SCALE,
                    **({'badge': str(described['badge'])[:80]} if described.get('badge') else {}),
                    # An animation plays by itself in the terminal, at its pace.
                    **({'autoplay': True, 'interval': described['play']} if described.get('play') else {}),
                    'controls': described['controls'], 'variants': manifest_variants}
        (work / 'explainer.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
        (work / 'module.html').write_text(source, encoding='utf-8')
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
    store.record(session, manifest_path, 'explainer', title=title, module=module, saved_as=saved, frames=total)
    review = _review([{**item, 'file': str(folder / item['file'])} for item in sheet], len(variants), bool(described.get('play')))
    return {'path': str(manifest_path), 'page': str(folder / 'index.html'), 'title': title, 'frames': total, 'play': described.get('play'),
            'variants': [{'options': _label(variant['values'], described['controls']), 'steps': [step.get('caption', '') for step in variant['steps']]} for variant in manifest_variants],
            'problems': problems, 'saved_as': saved, 'review': review}
