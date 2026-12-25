"""Pictures inside documents, for figure_find: the figures of a PDF, and the pictures in office files and e-books.

A PDF figure is drawn from the PDF itself, cut to the figure, at the size an answer needs: its lines and lettering stay
sharp however large it is shown, and a photo in it comes at its own resolution. Its caption ("Figure 2: ...") says what
it shows and where it is: the ink above the caption (below it, when nothing is above) across the caption's column, up
to the text before it. Pages without captions (slides, posters) give the drawings and photos that stand apart from
their text. A scanned page is one picture of text, so it gives none.

Office files (DOCX, PPTX, XLSX, ODT, ODP, ODS) and EPUB books hold their pictures as files: those come out at their own
size, with the alt text, caption or slide title the document gives them.

Poppler's tools read a PDF (pdftotext, pdftoppm), each in its own process under a time and memory limit. Nothing here
runs a document's scripts, follows its links or writes outside a temporary folder.
"""
from __future__ import annotations

import io, math, posixpath, re, shutil, subprocess, tempfile, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from . import store
from .pages import _words
from .store import FigureError

PDF_PAGES = 40  # pages read for figures: a book's later chapters are not
MOST = 24  # figures from one document
LONGEST = 2000  # px: the long side a PDF figure is drawn at
DPI = (110, 400)  # the least and the most a PDF figure is drawn at
LAYOUT_DPI = 50  # a page drawn this coarsely still shows where its ink is
CLEAR = 2.5  # points kept between a caption and the ink scan: more than one layout pixel (1.44 pt)
GAP_PT = 22  # an empty band this tall (in points) ends a figure: what is beyond it belongs to something else
MERGE_PT = 24  # on a page without captions, drawn parts this close (in points) are one figure
RUN_S = 40
MEMORY = 1536 * 1024 * 1024  # address space for one Poppler process
ZIP_MEMBER = 25 * 1024 * 1024
ZIP_TOTAL = 150 * 1024 * 1024
XML_BYTES = 16 * 1024 * 1024
PICTURE_FILE = re.compile(r'\.(png|jpe?g|gif|webp|svg|bmp|tiff?|emf|wmf)$', re.I)

_LATIN = r'(?:Figure|FIGURE|Fig\.?|FIG\.?|Abbildung|Abb\.|Figura|Figuur|Рис\.?|Рисунок)'
_TABLE = r'(?:Table|TABLE|Tab\.|Tabelle|Tabla|Tableau)'
_NUMBER = r'(?:[A-Z]?\d+(?:[.\-–]\d+)*|[IVXLC]+)[a-z]?'
# "Figure 2: ...", "Fig. 3. ...", "Fig. 3 The ..." (a capital next: not "Figure 3 shows ..."), "图 2 ..."
CAPTION = re.compile(rf'^\s*(?:{_LATIN}\s*{_NUMBER}\s*(?:[:.：．|—–]|\s-\s|\s+(?=[A-ZА-Я(]))|(?:图|圖|図)\s*{_NUMBER})')
TABLE = re.compile(rf'^\s*(?:{_TABLE}\s*{_NUMBER}\s*(?:[:.：．|—–]|\s-\s|\s+(?=[A-Z(]))|表\s*{_NUMBER})')

NS = {
    'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
    'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
    'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
    'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
    'p': 'http://schemas.openxmlformats.org/presentationml/2006/main',
    'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
    'v': 'urn:schemas-microsoft-com:vml',
    'rel': 'http://schemas.openxmlformats.org/package/2006/relationships',
    'cp': 'http://schemas.openxmlformats.org/package/2006/metadata/core-properties',
    'dc': 'http://purl.org/dc/elements/1.1/',
    'draw': 'urn:oasis:names:tc:opendocument:xmlns:drawing:1.0',
    'xlink': 'http://www.w3.org/1999/xlink',
    'svg': 'urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0',
    'text': 'urn:oasis:names:tc:opendocument:xmlns:text:1.0',
    'office': 'urn:oasis:names:tc:opendocument:xmlns:office:1.0',
    'container': 'urn:oasis:names:tc:opendocument:xmlns:container',
    'opf': 'http://www.idpf.org/2007/opf',
}
KINDS = {'pdf': 'PDF', 'docx': 'Word document', 'pptx': 'PowerPoint deck', 'xlsx': 'Excel workbook', 'odt': 'text document',
         'odp': 'presentation', 'ods': 'spreadsheet', 'odg': 'drawing', 'epub': 'e-book'}


def _q(prefix: str, name: str) -> str:
    return f'{{{NS[prefix]}}}{name}'


# --- which document

def kind_of(data: bytes, content_type: str = '') -> str | None:
    """'pdf', 'docx', 'pptx', 'xlsx', 'odt', 'odp', 'ods', 'odg' or 'epub' for a document figure_find can read; None
    for anything else (a web page, a picture, an archive of something else)."""
    if data[:5] == b'%PDF-' or (b'%PDF-' in data[:1024] and 'pdf' in content_type):
        return 'pdf'
    if data[:4] != b'PK\x03\x04':
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            if 'word/document.xml' in names:
                return 'docx'
            if 'ppt/presentation.xml' in names:
                return 'pptx'
            if 'xl/workbook.xml' in names:
                return 'xlsx'
            if 'mimetype' in names:
                mimetype = archive.read('mimetype')[:100].decode('ascii', 'ignore').strip()
                if mimetype == 'application/epub+zip':
                    return 'epub'
                odf = re.fullmatch(r'application/vnd\.oasis\.opendocument\.(text|presentation|spreadsheet|graphics)', mimetype)
                if odf:
                    return {'text': 'odt', 'presentation': 'odp', 'spreadsheet': 'ods', 'graphics': 'odg'}[odf.group(1)]
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    return None


def pictures(data: bytes, kind: str, query: str, origin: str, deadline: float | None = None) -> dict:
    """A document's pictures for figure_find, best first: each with its bytes (`direct`), what the document says it
    shows (`text`), where it is (`where`), and an address of its own (`urls`: the document's, with a #fragment).
    Also the document's title and, when not everything could be read, a note saying what was left out."""
    if kind == 'pdf':
        found = _pdf(data, origin, deadline)
    else:
        found = _packaged(data, kind)
    wanted = _words(query)
    items = []
    for order, picture in enumerate(found['pictures']):
        text = re.sub(r'\s+', ' ', picture.get('text') or '').strip()[:1500]  # a caption in full: it explains the figure
        overlap = len(_words(text) & wanted)
        items.append({'urls': [f"{origin}#{picture['anchor']}"], 'direct': picture['data'], 'text': text, 'where': picture['where'],
                      'overlap': overlap, 'score': (2 if picture.get('captioned') else 0) + min(overlap, 3), 'order': order})
    items.sort(key=lambda item: (-item['score'], item['order']))
    return {'title': found.get('title') or '', 'kind': KINDS.get(kind, kind), 'pictures': items[:MOST], 'note': found.get('note')}


# --- PDF

def _run(args: list[str], timeout: float = RUN_S) -> bytes:
    """One Poppler tool on the PDF, under a memory and CPU limit, with nothing of the worker's environment."""
    tool = shutil.which(args[0], path='/usr/bin:/bin:/usr/local/bin')
    if not tool:
        raise FigureError(f'{args[0]} (poppler-utils) is not installed on this machine, so PDFs cannot be read here.')
    limit = shutil.which('prlimit', path='/usr/bin:/bin')
    command = [limit, f'--as={MEMORY}', f'--cpu={int(timeout)}', '--', tool, *args[1:]] if limit else [tool, *args[1:]]
    try:
        done = subprocess.run(command, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': tempfile.gettempdir()})
    except subprocess.TimeoutExpired:
        raise FigureError(f'Reading the PDF took longer than {int(timeout)} s ({args[0]}).', 'external')
    if done.returncode != 0:
        said = (done.stderr.decode('utf-8', 'replace').strip().splitlines() or [''])[-1][:160]
        raise FigureError(f'The PDF could not be read ({args[0]}: {said or "exit " + str(done.returncode)}).', 'external')
    return done.stdout


class _Layout(HTMLParser):
    """pdftotext -bbox-layout's account of the pages: each page's size and its text blocks, lines and words (points,
    top left origin)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pages: list[dict] = []
        self._block = self._line = self._word = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'page':
            self.pages.append({'width': _float(values.get('width')), 'height': _float(values.get('height')), 'blocks': []})
        elif tag == 'block' and self.pages:
            self._block = {'box': _box(values), 'lines': []}
        elif tag == 'line' and self._block is not None:
            self._line = {'box': _box(values), 'words': []}
        elif tag == 'word' and self._line is not None:
            self._word = []

    def handle_data(self, data):
        if self._word is not None:
            self._word.append(data)

    def handle_endtag(self, tag):
        if tag == 'word' and self._word is not None and self._line is not None:
            word = ''.join(self._word).strip()
            if word:
                self._line['words'].append(word)
            self._word = None
        elif tag == 'line' and self._line is not None and self._block is not None:
            if self._line['words']:
                self._block['lines'].append(self._line)
            self._line = None
        elif tag == 'block' and self._block is not None:
            block, self._block = self._block, None
            block['text'] = ' '.join(' '.join(line['words']) for line in block['lines']).strip()
            if block['text']:
                self.pages[-1]['blocks'].append(block)


def _float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _box(values: dict) -> tuple[float, float, float, float]:
    return (_float(values.get('xmin')), _float(values.get('ymin')), _float(values.get('xmax')), _float(values.get('ymax')))


def _budget(deadline: float | None, most: float = RUN_S) -> float:
    """Seconds one Poppler step may take: RUN_S, or what is left of the find's time."""
    if deadline is None:
        return most
    left = deadline - time.time()
    if left < 2:
        raise FigureError('There was no time left to read the document.', 'external')
    return min(most, left)


def _pdf(data: bytes, origin: str, deadline: float | None = None) -> dict:
    folder = Path(tempfile.mkdtemp(prefix='opencode-figures-pdf-'))
    try:
        pdf = folder / 'in.pdf'
        pdf.write_bytes(data)
        info = _run(['pdfinfo', str(pdf)], timeout=_budget(deadline, 20)).decode('utf-8', 'replace')
        count = int((re.search(r'^Pages:\s+(\d+)', info, re.M) or [0, 0])[1])
        if not count:
            raise FigureError('The PDF has no pages that can be read.', 'external')
        last = min(count, PDF_PAGES)
        store.progress(f'reading the figures of a {count}-page PDF')
        layout = _Layout()
        layout.feed(_run(['pdftotext', '-cropbox', '-bbox-layout', '-f', '1', '-l', str(last), str(pdf), '-'], timeout=_budget(deadline)).decode('utf-8', 'replace'))
        pages = layout.pages[:last]
        title = _meta_title(info) or _first_page_title(pages)
        captioned = [index for index, page in enumerate(pages) if any(CAPTION.match(block['text']) for block in page['blocks'])]
        # A document whose figures carry captions is read by its captions; one without any (slides, a poster) by the
        # drawings and photos on each page that stand apart from its text.
        chosen = captioned or list(range(len(pages)))
        inks = _inks(pdf, folder, [index + 1 for index in chosen], deadline)
        regions = []
        for index in chosen:
            ink = inks.get(index + 1)
            if ink is None:
                continue
            page = pages[index]
            found = _captioned(page, ink) if captioned else _standing_apart(page, ink)
            regions.extend({**region, 'page': index + 1} for region in found)
            if len(regions) >= MOST:
                break
        regions = regions[:MOST]
        if regions:
            store.progress(f"drawing {len(regions)} figure{'s' if len(regions) != 1 else ''} from the PDF")
        with ThreadPoolExecutor(max_workers=3) as pool:
            drawn = list(pool.map(lambda item: _draw_region(pdf, folder, *item, deadline=deadline), enumerate(regions)))
        found_pictures = []
        for region, picture in zip(regions, drawn):
            if picture is None:
                continue
            label = region.get('label') or ''
            found_pictures.append({'data': picture, 'text': region.get('text') or '', 'captioned': bool(region.get('text')),
                                   'where': f"page {region['page']}" + (f', {label}' if label else ''),
                                   'anchor': f"page={region['page']}&figure={region['index']}"})
        note = f'Only pages 1 to {last} of {count} were read for figures.' if count > last else None
        return {'title': title, 'pictures': found_pictures, 'note': note}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _meta_title(info: str) -> str:
    match = re.search(r'^Title:[ \t]*(\S.*)$', info, re.M)
    title = (match.group(1).strip() if match else '')
    # Metadata titles are often a file name or a tool's placeholder.
    if not title or re.search(r'\.(tex|dvi|docx?|pptx?|pdf)$|^untitled|^microsoft (word|powerpoint)', title, re.I):
        return ''
    return title[:160]


def _first_page_title(pages: list[dict]) -> str:
    """The first page's largest lettering in its upper half: a paper's title, a deck's first slide title."""
    if not pages or not pages[0]['blocks']:
        return ''
    page = pages[0]
    # Lettering that runs across the page: not a stamp printed up its margin (seen: arXiv's identifier).
    upper = [block for block in page['blocks'] if block['box'][1] < page['height'] * 0.5 and not re.match(r'arXiv:', block['text'])
             and all(line['box'][2] - line['box'][0] >= line['box'][3] - line['box'][1] for line in block['lines'])]
    if not upper:
        return ''
    tallest = max(upper, key=lambda block: max(line['box'][3] - line['box'][1] for line in block['lines']))
    return tallest['text'][:160]


def _inks(pdf: Path, folder: Path, numbers: list[int], deadline: float | None = None) -> dict[int, Image.Image]:
    """Each chosen page drawn coarsely in grey, as a mask of where its ink is (255 where something is drawn)."""
    inks = {}
    for start, end in _runs(numbers):
        prefix = folder / f'layout{start}'
        _run(['pdftoppm', '-cropbox', '-gray', '-png', '-r', str(LAYOUT_DPI), '-f', str(start), '-l', str(end), str(pdf), str(prefix)], timeout=_budget(deadline))
        for number in range(start, end + 1):
            # pdftoppm names each page <prefix>-<number>.png, the number padded to the width of the last page's
            match = [p for p in folder.glob(f'layout{start}-*.png') if int(re.search(r'-(\d+)\.png$', p.name).group(1)) == number]
            if not match:
                continue
            path = match[0]
            with Image.open(path) as image:
                # Faint too: at this coarse size a thin letter's edge is a light grey (seen: the last "l" of a label
                # at a figure's edge cut off).
                inks[number] = image.convert('L').point(lambda value: 255 if value < 248 else 0)
    return inks


def _runs(numbers: list[int]) -> list[tuple[int, int]]:
    runs: list[list[int]] = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return [(start, end) for start, end in runs]


def _prose(block: dict, page: dict) -> bool:
    """Running text, a caption or a page's header or footer: what a figure does not include and does not cross."""
    text = block['text']
    if CAPTION.match(text) or TABLE.match(text):
        return True
    x0, y0, x1, y1 = block['box']
    if y1 < page['height'] * 0.07 or y0 > page['height'] * 0.93:
        return True  # a running head, a page number, a footer line
    weight = len(text) + len(re.findall(r'[㐀-鿿぀-ヿ가-힯]', text))  # a CJK character is as wide as two letters
    lines = len(block['lines'])
    width = x1 - x0
    if lines >= 2:
        return weight / lines >= 28 and width >= page['width'] * 0.25
    return weight >= 60 and width >= page['width'] * 0.4


def _column(caption: dict, prose: list[dict], page: dict) -> tuple[float, float]:
    """The x range a caption's figure may span: the caption's text column, or the whole text width for a caption that
    spans it (or sits centred across columns)."""
    x0, _, x1, _ = caption['box']
    body = [block for block in prose if block is not caption] or [caption]
    left = min(block['box'][0] for block in body)
    right = max(block['box'][2] for block in body)
    if x1 - x0 >= 0.5 * (right - left):
        return min(left, x0), max(right, x1)
    narrow = [block for block in body if block['box'][0] < x1 and block['box'][2] > x0
              and block['box'][2] - block['box'][0] < 0.6 * (right - left)]
    if narrow:
        return min([x0] + [block['box'][0] for block in narrow]), max([x1] + [block['box'][2] for block in narrow])
    return min(left, x0), max(right, x1)


def _captioned(page: dict, ink: Image.Image) -> list[dict]:
    scale = ink.width / page['width'] if page['width'] else LAYOUT_DPI / 72
    prose = [block for block in page['blocks'] if _prose(block, page)]
    regions = []
    for block in page['blocks']:
        if not CAPTION.match(block['text']):
            continue
        cx0, cx1 = _column(block, prose, page)
        beside = [other for other in prose if other is not block and other['box'][0] < cx1 and other['box'][2] > cx0]
        top = max([other['box'][3] for other in beside if other['box'][3] <= block['box'][1] + 1], default=0.0)
        # The scan keeps CLEAR of the caption: at the layout's 50 DPI its glyphs bleed a pixel past their text box, and
        # a scan that starts in that bleed runs on into the figure with the caption's width (seen with a CropBox).
        box = _ink_box(ink, scale, (cx0 - 8, top + 1, cx1 + 8, block['box'][1] - CLEAR), upward=True)
        limits = (top + 0.5, block['box'][1] - 0.5)
        if box is None:
            bottom = min([other['box'][1] for other in beside if other['box'][1] >= block['box'][3] - 1], default=page['height'])
            box = _ink_box(ink, scale, (cx0 - 8, block['box'][3] + CLEAR, cx1 + 8, bottom - 1), upward=False)
            limits = (block['box'][3] + 0.5, bottom - 0.5)
        if box is None:
            continue
        box = _below_heading(page, ink, scale, box, cx0) or box
        label = re.match(r'\s*(\S+\s*[^\s:.：．|—–]+)', block['text'])
        # The margin stops at the caption and at the text beyond the figure (seen: half a line of caption under three
        # figures).
        regions.append({'box': _padded(box, page, limits=limits), 'text': block['text'], 'label': label.group(1) if label else '', 'index': len(regions) + 1})
    return regions


def _ink_box(ink: Image.Image, scale: float, area: tuple[float, float, float, float], upward: bool) -> tuple[float, float, float, float] | None:
    """The figure in an area next to its caption: the ink nearest the caption, up to the first empty band of GAP_PT
    (what lies beyond such a band is another thing: a table, a paragraph's last line). None for no figure there."""
    x0, y0, x1, y1 = (max(0, round(area[0] * scale)), max(0, round(area[1] * scale)),
                      min(ink.width, round(area[2] * scale)), min(ink.height, round(area[3] * scale)))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    crop = ink.crop((x0, y0, x1, y1))
    rows = [any(crop.crop((0, row, crop.width, row + 1)).getdata()) for row in range(crop.height)]
    gap = max(2, round(GAP_PT * scale))
    order = range(crop.height - 1, -1, -1) if upward else range(crop.height)
    start = end = None
    empty = 0
    for row in order:
        if rows[row]:
            if start is None:
                start = row
            end, empty = row, 0
        elif start is not None:
            empty += 1
            if empty >= gap:
                break
        elif abs(row - (crop.height - 1 if upward else 0)) > gap * 2:
            break  # nothing next to the caption: the figure is not on this side
    if start is None:
        return None
    top, bottom = (end, start) if upward else (start, end)
    band = crop.crop((0, top, crop.width, bottom + 1)).getbbox()
    if not band:
        return None
    box = ((x0 + band[0]) / scale, (y0 + top + band[1]) / scale, (x0 + band[2]) / scale, (y0 + top + band[3]) / scale)
    if box[2] - box[0] < 36 or box[3] - box[1] < 24:
        return None  # a rule or a stray mark, not a figure
    return box


def _below_heading(page: dict, ink: Image.Image, scale: float, box: tuple[float, float, float, float], left: float):
    """The figure without the section heading right above it (seen: "Attention Visualizations" taken in with its
    figure): a single line at the top of the box that starts at the column's left edge, with nothing else drawn on
    its row. None when the box does not start with one."""
    # Lines, not blocks: pdftotext may put a heading in one block with stray words of the figure (seen: hidden labels
    # "Input-Input Layer5" in the heading's block). A line's box runs a few points beyond its ink (the font's ascent).
    heads = [line for block in page['blocks'] for line in block['lines']
             if abs(line['box'][0] - left) <= 4 and len(line['words']) >= 2 and line['box'][2] <= box[2] + 7
             and -7 <= line['box'][1] - box[1] <= 6 and line['box'][3] - box[1] <= 24]
    if not heads:
        return None
    x0, y0, x1, y1 = min(heads, key=lambda line: line['box'][1])['box']
    row = ink.crop((round(box[0] * scale), round(y0 * scale), round(box[2] * scale), round(y1 * scale) + 1))
    beside = row.crop((round((x1 - box[0]) * scale) + 3, 0, row.width, row.height)).getbbox()
    if beside:
        return None  # something else is drawn on that row: the line is part of the figure
    return _ink_box(ink, scale, (box[0], y1 + 1, box[2], box[3]), upward=False)


def _padded(box: tuple[float, float, float, float], page: dict, pad: float = 7.0, limits: tuple[float, float] | None = None) -> tuple[float, float, float, float]:
    """The box with a margin around it, kept on the page and, given `limits` (top, bottom), between them."""
    top, bottom = limits or (0.0, page['height'])
    return (max(0.0, box[0] - pad), max(top, min(box[1], box[1] - pad)), min(page['width'], box[2] + pad), min(bottom, max(box[3], box[3] + pad)))


def _standing_apart(page: dict, ink: Image.Image) -> list[dict]:
    """On a page without captions: the drawings and photos that stand apart from its text (text blocks are taken out
    first; the labels inside a drawing come back with it). A page that is one picture of text (a scan) gives none."""
    scale = ink.width / page['width'] if page['width'] else LAYOUT_DPI / 72
    bare = ink.copy()
    for block in page['blocks']:
        x0, y0, x1, y1 = block['box']
        bare.paste(0, (round(x0 * scale) - 1, round(y0 * scale) - 1, round(x1 * scale) + 2, round(y1 * scale) + 2))
    cell = 4
    columns, rows = math.ceil(bare.width / cell), math.ceil(bare.height / cell)
    small = bare.resize((columns, rows), Image.BOX)
    marked = {(x, y) for y in range(rows) for x in range(columns) if small.getpixel((x, y)) > 8}
    parts, seen = [], set()
    page_area = page['width'] * page['height']
    for start in sorted(marked, key=lambda p: (p[1], p[0])):
        if start in seen:
            continue
        stack, members = [start], []
        seen.add(start)
        while stack:
            x, y = stack.pop()
            members.append((x, y))
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    near = (x + dx, y + dy)  # a cell's near neighbours: a drawing's parts a few points apart are one
                    if near in marked and near not in seen:
                        seen.add(near)
                        stack.append(near)
        xs, ys = [x for x, _ in members], [y for _, y in members]
        parts.append((min(xs) * cell / scale, min(ys) * cell / scale, (max(xs) + 1) * cell / scale, (max(ys) + 1) * cell / scale))
    # One drawing's boxes stand a little apart (seen: a diagram's rows 20 points apart came out as two pieces, each too
    # small to keep): parts within MERGE_PT of each other are one figure.
    merged = True
    while merged:
        merged = False
        for one in range(len(parts)):
            for other in range(one + 1, len(parts)):
                a, b = parts[one], parts[other]
                if a[0] - MERGE_PT <= b[2] and b[0] - MERGE_PT <= a[2] and a[1] - MERGE_PT <= b[3] and b[1] - MERGE_PT <= a[3]:
                    parts[one] = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
                    del parts[other]
                    merged = True
                    break
            if merged:
                break
    regions = []
    for box in parts:
        width, height = box[2] - box[0], box[3] - box[1]
        if width * height < page_area * 0.04 or min(width, height) < 60:
            continue
        if width * height > page_area * 0.7 and page['height'] >= page['width']:
            continue  # a whole portrait page of ink: a scan
        # The labels and legends inside it come back with it.
        for block in page['blocks']:
            x0, y0, x1, y1 = block['box']
            if x0 >= box[0] - 6 and x1 <= box[2] + 6 and y0 >= box[1] - 6 and y1 <= box[3] + 6:
                box = (min(box[0], x0), min(box[1], y0), max(box[2], x1), max(box[3], y1))
        regions.append({'box': _padded(box, page), 'text': '', 'index': len(regions) + 1})
    title = _slide_title(page)
    for region in regions:
        region['text'] = title
    return sorted(regions, key=lambda region: -(region['box'][2] - region['box'][0]) * (region['box'][3] - region['box'][1]))[:3]


def _slide_title(page: dict) -> str:
    """A page's heading: its tallest lettering in the top third."""
    top = [block for block in page['blocks'] if block['box'][1] < page['height'] / 3]
    if not top:
        return ''
    tallest = max(top, key=lambda block: max(line['box'][3] - line['box'][1] for line in block['lines']))
    return tallest['text'][:160]


def _draw_region(pdf: Path, folder: Path, index: int, region: dict, deadline: float | None = None) -> bytes | None:
    """One figure drawn from the PDF at the resolution its size needs: LONGEST pixels on its long side, within DPI."""
    x0, y0, x1, y1 = region['box']
    longest = max(x1 - x0, y1 - y0)
    if longest <= 0:
        return None
    dpi = max(DPI[0], min(DPI[1], LONGEST * 72 / longest))
    to_px = lambda value: int(math.floor(value * dpi / 72))
    prefix = folder / f'figure{index}'
    try:
        _run(['pdftoppm', '-cropbox', '-png', '-r', f'{dpi:.0f}', '-f', str(region['page']), '-l', str(region['page']),
              '-x', str(to_px(x0)), '-y', str(to_px(y0)), '-W', str(max(1, math.ceil((x1 - x0) * dpi / 72))),
              '-H', str(max(1, math.ceil((y1 - y0) * dpi / 72))), '-singlefile', str(pdf), str(prefix)], timeout=_budget(deadline, 25))
    except FigureError:
        return None
    path = folder / f'figure{index}.png'
    if not path.is_file():
        return None
    data = path.read_bytes()
    if len(data) > 3 * 1024 * 1024:
        # A photograph drawn this large is several megabytes as PNG; as a high-quality JPEG it looks the same.
        with Image.open(io.BytesIO(data)) as image:
            out = io.BytesIO()
            image.convert('RGB').save(out, 'JPEG', quality=90, subsampling=0)
            data = out.getvalue()
    return data


# --- office files and e-books

def _packaged(data: bytes, kind: str) -> dict:
    """The pictures an office file or e-book holds, in document order, each with what the document says of it."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise FigureError('The document is damaged: it cannot be opened.', 'external')
    with archive:
        reader = {'docx': _docx, 'pptx': _pptx, 'xlsx': _xlsx, 'epub': _epub}.get(kind, _odf)
        try:
            described, title = reader(archive)
        except (KeyError, ElementTree.ParseError, ValueError):
            described, title = [], ''
        names = archive.namelist()
        listed = {member for member, *_ in described}
        # Pictures the document holds but does not place where they could be described still count.
        rest = [(name, '', '') for name in names if PICTURE_FILE.search(name) and name not in listed
                and not re.search(r'(^|/)(thumbnail|thumbnails)[^/]*$|^Thumbnails/', name, re.I)]
        found, total, unreadable = [], 0, 0
        for member, text, where in described + rest:
            if member is None:
                continue
            try:
                info = archive.getinfo(member)
            except KeyError:
                continue
            if info.file_size > ZIP_MEMBER or total + info.file_size > ZIP_TOTAL:
                continue
            total += info.file_size
            picture = _usable(archive.read(info))
            if picture is None:
                unreadable += PICTURE_FILE.search(member) is not None
                continue
            found.append({'data': picture, 'text': text or _file_title(member), 'captioned': bool(text), 'where': where or member.rsplit('/', 1)[-1],
                          'anchor': 'picture=' + member.rsplit('/', 1)[-1]})
        note = f'{unreadable} picture{"s are" if unreadable != 1 else " is"} in a format that cannot be shown here (EMF/WMF).' if unreadable else None
        return {'title': title, 'pictures': found, 'note': note}


def _usable(data: bytes) -> bytes | None:
    """A picture the terminal can show: PNG, JPEG, GIF, WebP and SVG as they are, BMP and TIFF as PNG."""
    if store.sniff(data) or data[:4096].lstrip().lower().startswith((b'<svg', b'<?xml')) and b'<svg' in data[:4096].lower():
        return data
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ('BMP', 'TIFF', 'DIB'):
                return None
            out = io.BytesIO()
            image.convert('RGBA' if 'A' in image.getbands() else 'RGB').save(out, 'PNG')
            return out.getvalue()
    except Exception:
        return None


def _file_title(member: str) -> str:
    stem = re.sub(PICTURE_FILE, '', member.rsplit('/', 1)[-1])
    return '' if re.fullmatch(r'(image|img|picture|media|pic)?[-_ ]?\d*', stem, re.I) else re.sub(r'[-_]+', ' ', stem)


def _xml(archive: zipfile.ZipFile, name: str):
    info = archive.getinfo(name)
    if info.file_size > XML_BYTES:
        raise ValueError(f'{name} is too large')
    return ElementTree.fromstring(archive.read(info))


def _rels(archive: zipfile.ZipFile, name: str, folder: str) -> dict[str, str]:
    """A part's relationships: id to the archive member it names (external links left out)."""
    try:
        root = _xml(archive, name)
    except KeyError:
        return {}
    found = {}
    for relation in root.iter(_q('rel', 'Relationship')):
        target = relation.get('Target') or ''
        if relation.get('TargetMode') == 'External' or not target:
            continue
        found[relation.get('Id')] = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(folder, target))
    return found


def _text(element) -> str:
    return re.sub(r'\s+', ' ', ''.join(element.itertext())).strip() if element is not None else ''


def _core_title(archive: zipfile.ZipFile) -> str:
    try:
        return _text(_xml(archive, 'docProps/core.xml').find('dc:title', NS))[:160]
    except (KeyError, ElementTree.ParseError, ValueError):
        return ''


def _docx(archive: zipfile.ZipFile) -> tuple[list, str]:
    rels = _rels(archive, 'word/_rels/document.xml.rels', 'word')
    root = _xml(archive, 'word/document.xml')
    parents = {child: parent for parent in root.iter() for child in parent}
    paragraph_tag = _q('w', 'p')
    found = []
    for element in root.iter():
        if element.tag not in (_q('w', 'drawing'), _q('w', 'pict'), _q('w', 'object')):
            continue
        blip = element.find('.//a:blip', NS)
        ref = blip.get(_q('r', 'embed')) or blip.get(_q('r', 'link')) if blip is not None else None
        if ref is None:
            image = element.find('.//v:imagedata', NS)
            ref = image.get(_q('r', 'id')) if image is not None else None
        member = rels.get(ref) if ref else None
        if not member:
            continue
        properties = element.find('.//wp:docPr', NS)
        said = ((properties.get('descr') or properties.get('title') or '') if properties is not None else '').strip()
        paragraph = element
        while paragraph is not None and paragraph.tag != paragraph_tag:
            paragraph = parents.get(paragraph)
        caption = _docx_caption(paragraph, parents) if paragraph is not None else ''
        found.append((member, caption or said, ''))
    return found, _core_title(archive)


def _docx_caption(paragraph, parents) -> str:
    """The caption of a picture in this paragraph: the paragraph itself, or the one after or before it, when it reads
    "Figure N ..." or is styled as a caption."""
    holder = parents.get(paragraph)
    siblings = list(holder) if holder is not None else [paragraph]
    at = siblings.index(paragraph)
    for candidate in [paragraph] + siblings[at + 1:at + 3] + siblings[max(0, at - 1):at][::-1]:
        if candidate.tag != _q('w', 'p'):
            continue
        text = _text(candidate)
        style = candidate.find('w:pPr/w:pStyle', NS)
        styled = style is not None and re.search(r'caption|题注|beschriftung|légende', style.get(_q('w', 'val')) or '', re.I)
        if text and (CAPTION.match(text) or styled):
            return text
    return ''


def _pptx(archive: zipfile.ZipFile) -> tuple[list, str]:
    slides = sorted((int(match.group(1)), name) for name in archive.namelist()
                    if (match := re.fullmatch(r'ppt/slides/slide(\d+)\.xml', name)))
    found, first_title = [], ''
    for number, name in slides:
        rels = _rels(archive, f'ppt/slides/_rels/slide{number}.xml.rels', 'ppt/slides')
        root = _xml(archive, name)
        title = ''
        for shape in root.iter(_q('p', 'sp')):
            holder = shape.find('p:nvSpPr/p:nvPr/p:ph', NS)
            if holder is not None and holder.get('type') in ('title', 'ctrTitle'):
                title = _text(shape)
                break
        first_title = first_title or title
        parents = {child: parent for parent in root.iter() for child in parent}
        for blip in root.iter(_q('a', 'blip')):
            member = rels.get(blip.get(_q('r', 'embed')) or '')
            if not member:
                continue
            owner = blip
            while owner is not None and owner.tag not in (_q('p', 'pic'), _q('p', 'sp')):
                owner = parents.get(owner)
            properties = owner.find('.//p:cNvPr', NS) if owner is not None else None
            said = (properties.get('descr') or '').strip() if properties is not None else ''
            found.append((member, said or title, f'slide {number}'))
    return found, _core_title(archive) or first_title


def _xlsx(archive: zipfile.ZipFile) -> tuple[list, str]:
    found = []
    for name in sorted(n for n in archive.namelist() if re.fullmatch(r'xl/drawings/drawing\d+\.xml', n)):
        rels = _rels(archive, f'xl/drawings/_rels/{posixpath.basename(name)}.rels', 'xl/drawings')
        root = _xml(archive, name)
        for picture in root.iter(_q('xdr', 'pic')):
            blip = picture.find('.//a:blip', NS)
            member = rels.get(blip.get(_q('r', 'embed')) or '') if blip is not None else None
            properties = picture.find('.//xdr:cNvPr', NS)
            if member:
                found.append((member, (properties.get('descr') or '') if properties is not None else '', ''))
    return found, _core_title(archive)


def _odf(archive: zipfile.ZipFile) -> tuple[list, str]:
    root = _xml(archive, 'content.xml')
    parents = {child: parent for parent in root.iter() for child in parent}
    found = []
    for frame in root.iter(_q('draw', 'frame')):
        image = frame.find('draw:image', NS)
        href = (image.get(_q('xlink', 'href')) or '') if image is not None else ''
        if not href or re.match(r'^[a-z]+:', href, re.I):
            continue  # nothing held, or a picture linked from elsewhere
        member = posixpath.normpath(href.lstrip('./'))
        said = _text(frame.find('svg:title', NS)) or _text(frame.find('svg:desc', NS))
        holder = parents.get(frame)
        where = ''
        while holder is not None and holder.tag != _q('draw', 'page'):
            if holder.tag == _q('text', 'p') and not said:
                text = _text(holder)
                said = text if CAPTION.match(text) or len(text) < 200 else ''
            holder = parents.get(holder)
        if holder is not None:
            where = holder.get(_q('draw', 'name')) or ''
        found.append((member, said, where))
    try:
        title = _text(_xml(archive, 'meta.xml').find('.//dc:title', NS))
    except (KeyError, ElementTree.ParseError, ValueError):
        title = ''
    return found, title[:160]


class _Chapter(HTMLParser):
    """An e-book chapter's pictures, with alt text or their figure's caption."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pictures: list[list[str]] = []
        self._figure: list[int] | None = None
        self._caption: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'figure':
            self._figure = []
        elif tag == 'figcaption':
            self._caption = []
        elif tag in ('img', 'image'):
            source = values.get('src') or values.get('xlink:href') or values.get('href') or ''
            if source:
                self.pictures.append([source, (values.get('alt') or '').strip()])
                if self._figure is not None:
                    self._figure.append(len(self.pictures) - 1)

    def handle_data(self, data):
        if self._caption is not None:
            self._caption.append(data)

    def handle_endtag(self, tag):
        if tag == 'figcaption' and self._caption is not None:
            caption = re.sub(r'\s+', ' ', ''.join(self._caption)).strip()
            for index in self._figure or []:
                self.pictures[index][1] = caption or self.pictures[index][1]
            self._caption = None
        elif tag == 'figure':
            self._figure = None


def _epub(archive: zipfile.ZipFile) -> tuple[list, str]:
    container = _xml(archive, 'META-INF/container.xml')
    rootfile = container.find('.//container:rootfile', NS)
    package = rootfile.get('full-path') if rootfile is not None else ''
    opf = _xml(archive, package)
    base = posixpath.dirname(package)
    manifest = {item.get('id'): posixpath.normpath(posixpath.join(base, item.get('href') or ''))
                for item in opf.iter(_q('opf', 'item'))}
    found = []
    for reference in opf.iter(_q('opf', 'itemref')):
        chapter = manifest.get(reference.get('idref'))
        if not chapter:
            continue
        try:
            info = archive.getinfo(chapter)
        except KeyError:
            continue
        if info.file_size > XML_BYTES:
            continue
        reader = _Chapter()
        reader.feed(archive.read(info).decode('utf-8', 'replace'))
        for source, text in reader.pictures:
            member = posixpath.normpath(posixpath.join(posixpath.dirname(chapter), source.split('#')[0]))
            found.append((member, text, posixpath.basename(chapter)))
    title = _text(opf.find('.//dc:title', NS))
    return found, title[:160]
