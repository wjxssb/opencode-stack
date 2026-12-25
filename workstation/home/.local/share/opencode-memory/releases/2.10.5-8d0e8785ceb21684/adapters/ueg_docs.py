"""UEG document and media adapter: PDF, Word, PowerPoint, Excel, zip archives, images, audio/video.

JSON lines on stdin, one answer per line on stdout:
  {"op": "parse", "id", "kind", "path", "sha"}           -> {"id", "items", "coverage", "errors", "sha"}
  {"op": "extract", "id", "kind", "path", "sha", "loc"}  -> {"id", "content_b64"} | {"id", "why"}
The file is read once and its sha256 compared with "sha": a file that changed since it was hashed answers coverage/why
"outdated" (nothing is read from bytes other than those recorded). Deterministic: the same bytes give the same items.

Items have no byte range in the file (start = end = 0): where they are is `loc` (page and box, part and index, slide and
shape, sheet and range, time). `text` is what the element holds (for its hashes; the caller does not store it); `norm`
replaces it for the normalised hash where the format has a better notion (an image's average hash survives re-encoding).
Nothing is indexed pixel by pixel or frame by frame. Read up front, bounded: an image's text lines with their boxes (local
tesseract; images 160x48 to 25 MP), a media file's chapters and subtitle cues (container data, nothing decoded), and the scenes
of a video up to 5 minutes (one 160-pixel-wide decode, each scene named by its first frame's average hash). Anything finer (a
region's pixels, a time range's frames, objects and controls without text) is read only by "extract", when asked.
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
import xml.etree.ElementTree as ET

LIMITS = {"zip_entries": 5000, "xml_bytes": 64 << 20, "pages": 2000, "text": 1 << 20, "outline": 500, "formulas": 5000, "cues": 5000, "scenes": 500, "chapters": 500}
NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
WS = re.compile(r"\s+")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def some(n, one, many=None):
    return f"{n} {one if n == 1 else many or one + 's'}"


class Items:
    """What a file holds. `left`: what is in it and is in no item; a file with such parts is "partial", and says which."""
    def __init__(self):
        self.items, self.paths, self.left = [], {}, []

    def leave(self, n, one, many=None):
        if n > 0:
            self.left.append(some(n, one, many))

    def done(self, partial=False):
        return self.items, ("partial" if partial or self.left else "parsed"), ("not read: " + "; ".join(self.left) if self.left else None)

    def add(self, kind, name, parent, loc, text="", sig=None, norm=None, ordinal=None):
        base = (self.items[parent]["path"] + "/" if parent >= 0 else "") + (name if name else f"<{ordinal or kind}>")
        n = self.paths.get(base, 0) + 1
        self.paths[base] = n
        it = {"kind": kind, "name": name, "path": base if n == 1 else f"{base}#{n}", "start": 0, "end": 0, "parent": parent,
              "loc": loc, "text": text[: LIMITS["text"]], "sig": sig or f"{kind} {name or ''}".strip()}
        if norm is not None:
            it["norm"] = norm
        self.items.append(it)
        return len(self.items) - 1


# ---------------------------------------------------------------- PDF
def fitz():
    try:
        import pymupdf as m
    except ImportError:
        import fitz as m
    return m


class Locked(Exception):
    """The file is encrypted: nothing of it can be read without its password."""


class Refused(Exception):
    """Reading it would pass a safety limit (decompressed size, pixel count, entries)."""


def pdf(data):
    m = fitz()
    doc = m.open(stream=data, filetype="pdf")
    if doc.needs_pass:
        raise Locked("the PDF is encrypted")
    out, no_text, notes, fields = Items(), 0, 0, 0
    toc = doc.get_toc(simple=True)
    out.leave(len(toc) - LIMITS["outline"], "entry of the outline", "entries of the outline")
    out.leave(len(doc) - LIMITS["pages"], "page after page 2000", "pages after page 2000")
    for e in toc[: LIMITS["outline"]]:
        out.add("section", e[1].strip()[:200] or None, -1, {"page": e[2], "level": e[0]}, e[1], sig=f"section h{e[0]} {e[1][:80]}", ordinal="section")
    for i, page in enumerate(doc):
        if i >= LIMITS["pages"]:
            break
        text = page.get_text()
        p = out.add("page", None, -1, {"page": i + 1, "size": [round(page.rect.width), round(page.rect.height)]}, text, sig=f"page {i + 1}", ordinal="page")
        blocks = [b for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]
        for b in blocks:
            out.add("block", None, p, {"page": i + 1, "bbox": [round(x, 1) for x in b[:4]]}, b[4], sig=f"block {WS.sub(' ', b[4]).strip()[:60]}", ordinal="¶")
        for k, img in enumerate(page.get_image_info(hashes=True)):
            digest = img.get("digest")
            digest = digest.hex() if isinstance(digest, (bytes, bytearray)) else str(digest)
            out.add("figure", None, p, {"page": i + 1, "bbox": [round(x, 1) for x in img["bbox"]], "size": [img.get("width"), img.get("height")]}, digest, sig="figure", ordinal="figure")
        if not text.strip():
            no_text += 1
            out.items[p]["loc"]["needs_ocr"] = True
        notes += sum(1 for a in page.annots() if a.info.get("content", "").strip())
        fields += sum(1 for w in page.widgets() if w.field_value)
    out.leave(no_text, "page without text (a scan or a drawing: read the page as a picture)", "pages without text (scans or drawings: read such a page as a picture)")
    out.leave(notes, "comment")
    out.leave(fields, "filled form field")
    return *out.done(), no_text


def pdf_extract(data, loc):
    m = fitz()
    doc = m.open(stream=data, filetype="pdf")
    page = doc[loc["page"] - 1]
    if "bbox" in loc and loc.get("region"):
        pix = page.get_pixmap(clip=m.Rect(*loc["bbox"]), dpi=loc.get("dpi", 96))
        return pix.samples
    if "bbox" in loc:
        for b in page.get_text("blocks"):
            if b[6] == 0 and [round(x, 1) for x in b[:4]] == loc["bbox"]:
                return b[4].encode()
        return None
    return page.get_text().encode()


# ---------------------------------------------------------------- Office (zip + XML, standard library only)
def xml(z, name):
    info = z.getinfo(name)
    if info.file_size > LIMITS["xml_bytes"]:
        raise Refused(f"{name} would decompress to {info.file_size} bytes, over the limit of {LIMITS['xml_bytes']}")
    return ET.fromstring(z.read(name))


def rels(z, part):
    d, f = part.rsplit("/", 1) if "/" in part else ("", part)
    name = f"{d}/_rels/{f}.rels" if d else f"_rels/{f}.rels"
    if name not in z.namelist():
        return {}
    out = {}
    for r in xml(z, name).findall("rel:Relationship", NS):
        t = r.get("Target")
        out[r.get("Id")] = t if t.startswith("/") else (f"{d}/{t}" if d else t)
    return {k: re.sub(r"[^/]+/\.\./", "", v.lstrip("/")) for k, v in out.items()}


def text_of(el, tag):
    return "".join(t.text or "" for t in el.iter(tag))


def blocks(z, part):
    """The paragraphs and tables of the body in order, those inside content controls (a cover, a form, a contents list) too."""
    W = "{%s}" % NS["w"]
    def of(el):
        for child in el:
            if child.tag == W + "sdt":
                inner = child.find("w:sdtContent", NS)
                yield from of(inner if inner is not None else [])
            else:
                yield child
    return list(of(xml(z, part).find("w:body", NS)))


def docx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    body = blocks(z, "word/document.xml")
    out, stack = Items(), []  # stack of (level, index)
    W = "{%s}" % NS["w"]
    for idx, child in enumerate(body):
        parent = stack[-1][1] if stack else -1
        if child.tag == W + "p":
            style = child.find("w:pPr/w:pStyle", NS)
            style = style.get(W + "val") if style is not None else ""
            text = text_of(child, W + "t")
            m = re.match(r"(?i)^(?:heading|标题)\s*(\d)$", style)
            level = int(m.group(1)) if m else (0 if style.lower() == "title" else None)
            if level is not None and text.strip():
                while stack and stack[-1][0] >= level:
                    stack.pop()
                parent = stack[-1][1] if stack else -1
                i = out.add("section", text.strip()[:200], parent, {"part": "word/document.xml", "index": idx}, text, sig=f"section h{level} {text.strip()[:80]}")
                stack.append((level, i))
            elif text.strip():
                out.add("paragraph", None, parent, {"part": "word/document.xml", "index": idx}, text, sig=f"paragraph {text.strip()[:60]}", ordinal="¶")
        elif child.tag == W + "tbl":
            rows = ["\t".join(text_of(c, W + "t") for c in r.findall("w:tc", NS)) for r in child.findall("w:tr", NS)]
            out.add("table", None, parent, {"part": "word/document.xml", "index": idx, "rows": len(rows)}, "\n".join(rows), sig=f"table {len(rows)} rows", ordinal="table")
    for kind, one in (("footnotes", "footnote"), ("endnotes", "endnote"), ("comments", "comment")):
        if f"word/{kind}.xml" in z.namelist():  # the separators Word puts in every such part say nothing
            out.leave(sum(1 for n in xml(z, f"word/{kind}.xml") if text_of(n, W + "t").strip()), one)
    out.leave(sum(1 for n in z.namelist() if re.fullmatch(r"word/(header|footer)\d*\.xml", n) and text_of(xml(z, n), W + "t").strip()), "header or footer", "headers and footers")
    out.leave(sum(1 for n in z.namelist() if n.startswith("word/media/")), "picture")
    out.leave(sum(1 for n in z.namelist() if re.fullmatch(r"word/charts/chart\d*\.xml", n)), "chart")
    return *out.done(), 0


def docx_extract(data, loc):
    z = zipfile.ZipFile(io.BytesIO(data))
    child = blocks(z, loc["part"])[loc["index"]]
    W = "{%s}" % NS["w"]
    if child.tag == W + "tbl":
        return "\n".join("\t".join(text_of(c, W + "t") for c in r.findall("w:tc", NS)) for r in child.findall("w:tr", NS)).encode()
    return text_of(child, W + "t").encode()


def slides(z):
    pres = xml(z, "ppt/presentation.xml")
    rl = rels(z, "ppt/presentation.xml")
    return [rl[s.get("{%s}id" % NS["r"])] for s in pres.findall("p:sldIdLst/p:sldId", NS)]


def shapes(z, part):
    tree = xml(z, part)
    out = []
    for g in tree.iter("{%s}graphicFrame" % NS["p"]):  # a table: its rows
        rows = ["\t".join(text_of(c, "{%s}t" % NS["a"]) for c in r.findall("a:tc", NS)) for r in g.iter("{%s}tr" % NS["a"])]
        nv, off, ext = g.find("p:nvGraphicFramePr/p:cNvPr", NS), g.find("p:xfrm/a:off", NS), g.find("p:xfrm/a:ext", NS)
        if rows:
            out.append({"id": nv.get("id") if nv is not None else None, "name": nv.get("name") if nv is not None else None, "title": False, "text": "\n".join(rows),
                        "box": [int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy"))] if off is not None and ext is not None else None})
    for sp in tree.iter("{%s}sp" % NS["p"]):
        nv = sp.find("p:nvSpPr/p:cNvPr", NS)
        ph = sp.find("p:nvSpPr/p:nvPr/p:ph", NS)
        paras = ["".join(t.text or "" for t in p.iter("{%s}t" % NS["a"])) for p in sp.iter("{%s}p" % NS["a"])]
        # where it is on the slide: offset and size in EMU (a placeholder without its own xfrm takes the layout's: None here)
        off, ext = sp.find("p:spPr/a:xfrm/a:off", NS), sp.find("p:spPr/a:xfrm/a:ext", NS)
        box = [int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy"))] if off is not None and ext is not None else None
        out.append({"id": nv.get("id") if nv is not None else None, "name": nv.get("name") if nv is not None else None,
                    "title": ph is not None and ph.get("type") in ("title", "ctrTitle"), "text": "\n".join(paras), "box": box})
    return out


def pptx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    out = Items()
    for n, part in enumerate(slides(z)):
        sh = shapes(z, part)
        title = next((s["text"].strip() for s in sh if s["title"] and s["text"].strip()), None)
        s = out.add("slide", None, -1, {"part": part, "slide": n + 1, "title": title}, "\n".join(x["text"] for x in sh), sig=f"slide {title or n + 1}", ordinal="slide")
        for x in sh:
            if x["text"].strip():
                where = {"part": part, "slide": n + 1, "shape": x["id"], "name": x["name"]}
                if x["box"]:
                    where["box_emu"] = x["box"]
                out.add("shape", None, s, where, x["text"], sig=f"shape {x['text'].strip()[:60]}", ordinal="shape")
        notes = [v for v in rels(z, part).values() if "notesSlide" in v]
        if notes and notes[0] in z.namelist():
            t = "\n".join(x["text"] for x in shapes(z, notes[0]) if x["text"].strip())
            if t.strip():
                out.add("notes", None, s, {"part": notes[0], "slide": n + 1}, t, sig="notes", ordinal="notes")
    names = z.namelist()
    out.leave(sum(1 for n in names if n.startswith("ppt/media/")), "picture or media file", "pictures and media files")
    out.leave(sum(1 for n in names if re.fullmatch(r"ppt/charts/chart\d*\.xml", n)), "chart")
    out.leave(sum(1 for n in names if re.fullmatch(r"ppt/diagrams/data\d*\.xml", n)), "diagram")
    out.leave(sum(1 for n in names if re.fullmatch(r"ppt/comments/.*\.xml", n)), "comment list")
    return *out.done(), 0


def pptx_extract(data, loc):
    z = zipfile.ZipFile(io.BytesIO(data))
    sh = shapes(z, loc["part"])
    if "shape" in loc:
        hit = [x for x in sh if x["id"] == loc["shape"]]
        return hit[0]["text"].encode() if len(hit) == 1 else None
    return "\n".join(x["text"] for x in sh if not loc.get("notes") or x["text"].strip()).encode()


def strings(z):
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    return ["".join(t.text or "" for t in si.iter("{%s}t" % NS["s"])) for si in xml(z, "xl/sharedStrings.xml").findall("s:si", NS)]


def cell_value(c, shared):
    v = c.find("s:v", NS)
    val = (v.text if v is not None else "") or ""
    if c.get("t") == "s" and val.isdigit() and int(val) < len(shared):
        return shared[int(val)]
    if c.get("t") == "inlineStr":
        return text_of(c, "{%s}t" % NS["s"])
    return val


def cells(z, part, shared, max_rows=None):
    rows = []
    for r in xml(z, part).iter("{%s}row" % NS["s"]):
        vals = []
        for c in r.findall("s:c", NS):
            v = c.find("s:v", NS)
            t = c.get("t")
            val = (v.text if v is not None else "") or ""
            if t == "s" and val.isdigit() and int(val) < len(shared):
                val = shared[int(val)]
            elif t == "inlineStr":
                val = text_of(c, "{%s}t" % NS["s"])
            vals.append(f"{c.get('r')}={val}")
        rows.append("\t".join(vals))
        if max_rows and len(rows) >= max_rows:
            break
    return rows


def xlsx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    wb = xml(z, "xl/workbook.xml")
    rl = rels(z, "xl/workbook.xml")
    shared = strings(z)
    out = Items()
    for sheet in wb.findall("s:sheets/s:sheet", NS):
        part = rl.get(sheet.get("{%s}id" % NS["r"]))
        if not part or part not in z.namelist():
            continue
        tree = xml(z, part)
        dim = tree.find("s:dimension", NS)
        ref = dim.get("ref") if dim is not None else None
        head = cells(z, part, shared, max_rows=1)
        i = out.add("sheet", sheet.get("name"), -1, {"part": part, "ref": ref}, sha(z.read(part)), sig=f"sheet {sheet.get('name')} {ref or ''} {head[0][:80] if head else ''}".strip(), norm=head[0] if head else "")
        # its columns (the first row's labels) and its formulas, each an element named by its cell; plain values are read by range
        # when asked (a sheet of 100 000 numbers is not 100 000 elements)
        first = next(tree.iter("{%s}row" % NS["s"]), None)
        for c in (first.findall("s:c", NS) if first is not None else []):
            label = cell_value(c, shared)
            if label.strip() and not re.match(r"^-?[\d.,]+$", label.strip()):
                out.add("column", label.strip()[:120], i, {"part": part, "sheet": sheet.get("name"), "cell": c.get("r")}, label, sig=f"column {label.strip()[:60]} ({c.get('r')})")
        n = 0
        for c in tree.iter("{%s}c" % NS["s"]):
            f = c.find("s:f", NS)
            if f is None or not (f.text or "").strip():
                continue
            n += 1
            if n > LIMITS["formulas"]:
                continue
            out.add("formula", c.get("r"), i, {"part": part, "sheet": sheet.get("name"), "cell": c.get("r")}, f"={f.text}", sig=f"formula {c.get('r')} ={f.text[:80]} -> {cell_value(c, shared)[:30]}", norm=f"={f.text}")
        out.leave(n - LIMITS["formulas"], f"formula of sheet {sheet.get('name')}", f"formulas of sheet {sheet.get('name')}")
        for t in rels(z, part).values():
            if "/tables/" in t and t in z.namelist():
                tb = xml(z, t)
                out.add("table", tb.get("name"), i, {"part": t, "ref": tb.get("ref"), "sheet": sheet.get("name")}, ET.tostring(tb).decode(), sig=f"table {tb.get('name')} {tb.get('ref')}")
    dn = wb.find("s:definedNames", NS)
    for d in (dn if dn is not None else []):
        out.add("name", d.get("name"), -1, {"part": "xl/workbook.xml"}, d.text or "", sig=f"name {d.get('name')} = {(d.text or '')[:80]}")
    names = z.namelist()
    out.leave(sum(1 for n in names if re.fullmatch(r"xl/charts/chart\d*\.xml", n)), "chart")
    out.leave(sum(1 for n in names if re.fullmatch(r"xl/(comments\d*|threadedComments/.*)\.xml", n)), "comment list")
    out.leave(sum(1 for n in names if n.startswith("xl/media/")), "picture")
    out.leave(sum(1 for n in names if n == "xl/vbaProject.bin"), "macro project")
    return *out.done(), 0


def xlsx_extract(data, loc):
    z = zipfile.ZipFile(io.BytesIO(data))
    if loc.get("cell"):  # one cell: its formula (if any) and value, as the file holds them now
        c = next((x for x in xml(z, loc["part"]).iter("{%s}c" % NS["s"]) if x.get("r") == loc["cell"]), None)
        if c is None:
            return None
        f = c.find("s:f", NS)
        return ((f"={f.text} -> " if f is not None and f.text else "") + cell_value(c, strings(z))).encode()
    return "\n".join(cells(z, loc["part"], strings(z))).encode()


def zip_(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    out = Items()
    infos = z.infolist()
    for info in infos[: LIMITS["zip_entries"]]:
        if not info.is_dir():
            out.add("entry", info.filename, -1, {"entry": info.filename, "size": info.file_size}, f"{info.CRC:08x}:{info.file_size}", sig=f"entry {info.filename}")
    more = len(infos) - LIMITS["zip_entries"]
    # names and sizes only, always: what is in the entries is read by nobody here
    return out.items, "outline", "not read: what is in its entries" + (f"; {some(more, 'entry', 'entries')} after entry {LIMITS['zip_entries']}" if more > 0 else ""), 0


# ---------------------------------------------------------------- images and media
def image(data):
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Image.DecompressionBombError as e:
        raise Refused(str(e))
    small = im.convert("L").resize((8, 8))
    px = list(small.getdata())
    avg = sum(px) / 64
    ahash = "%016x" % int("".join("1" if p >= avg else "0" for p in px), 2)
    out = Items()
    i = out.add("image", None, -1, {"size": list(im.size), "mode": im.mode, "format": im.format}, sha(im.tobytes()), sig=f"image {im.size[0]}x{im.size[1]} {im.mode}", norm=ahash, ordinal="image")
    # the text it shows (labels of buttons, menus, titles), line by line with its box: what a question about the screenshot
    # names. Objects and controls without text are not guessed here: a region is read and judged when asked (readRegion).
    lines = ocr_lines(im)
    if isinstance(lines, str):
        out.left.append(lines)
        lines = []
    if getattr(im, "n_frames", 1) > 1:
        out.leave(im.n_frames - 1, "further frame or page", "further frames or pages")
    for t, box, conf in lines:
        out.add("text", None, i, {"bbox": box, "size": list(im.size), "conf": conf}, t, sig=f"text {t[:60]}", ordinal="text")
    return *out.done(), 0


OCR_MIN = (160, 48)  # smaller images (icons) carry no text worth reading
OCR_MAX_PIXELS = 25_000_000


def ocr_lines(im):
    """Text lines of an image with their boxes [x0, y0, x1, y1] (pixels) and mean confidence, by local tesseract (English and
    Simplified Chinese when installed). A string (what was not read, and why) when they could not be read."""
    exe = shutil.which("tesseract")
    if exe is None:
        return "the text in it (no tesseract on this machine)"
    w, h = im.size
    if w < OCR_MIN[0] or h < OCR_MIN[1]:
        return f"any text in it ({w}x{h} pixels: too small for the text reader, look at it)"
    if w * h > OCR_MAX_PIXELS:
        return f"the text in it ({w}x{h} pixels, over {OCR_MAX_PIXELS // 1_000_000} million)"
    have = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=20).stdout.split()
    langs = [x for x in ("eng", "chi_sim") if x in have] or ["eng"]
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "PNG")
    r = subprocess.run([exe, "stdin", "stdout", "-l", "+".join(langs), "--psm", "3", "tsv"], input=buf.getvalue(), capture_output=True, timeout=120,
                       env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if r.returncode != 0:
        return "the text in it (the text reader failed)"
    lines = {}
    for row in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12 or f[0] != "5" or not f[11].strip():
            continue
        conf = float(f[10])
        if conf < 50:
            continue
        x, y, ww, hh = int(f[6]), int(f[7]), int(f[8]), int(f[9])
        lines.setdefault((int(f[2]), int(f[3]), int(f[4])), []).append((x, y, x + ww, y + hh, f[11].strip(), conf))
    out = []
    for words in lines.values():
        words.sort()
        # one line of the page may hold several labels side by side (buttons in a row): split where the gap is wide
        height = max(w[3] - w[1] for w in words)
        runs = [[words[0]]]
        for w in words[1:]:
            (runs[-1].append(w) if w[0] - runs[-1][-1][2] <= 1.5 * height else runs.append([w]))
        for run in runs:
            parts = [w[4] for w in run]
            cjk = all(re.match(r"^[\u3000-\u9fff\uff00-\uffef]+$", t) for t in parts)
            text = ("" if cjk else " ").join(parts)
            if re.search(r"[\w\u4e00-\u9fff]", text):
                box = [min(w[0] for w in run), min(w[1] for w in run), max(w[2] for w in run), max(w[3] for w in run)]
                out.append((text, box, round(sum(w[5] for w in run) / len(run))))
    out.sort(key=lambda x: (x[1][1] // 16, x[1][0]))  # rows (within 16 px), left to right
    return out[:500]


def image_extract(data, loc):
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    if loc.get("bbox"):
        im = im.crop(tuple(int(x) for x in loc["bbox"]))
    return im.convert("RGB").tobytes()


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "-show_chapters", path], capture_output=True, timeout=60)
    if r.returncode != 0:
        raise ValueError(r.stderr.decode(errors="replace")[:300])
    return json.loads(r.stdout)


def media(path):
    info = probe(path)
    fmt = info.get("format", {})
    out = Items()
    m = out.add("media", None, -1, {"duration": float(fmt.get("duration", 0) or 0), "format": fmt.get("format_name")},
                json.dumps({k: fmt.get(k) for k in ("duration", "format_name", "bit_rate")}, sort_keys=True), sig=f"media {fmt.get('format_name')} {fmt.get('duration')}", ordinal="media")
    duration = float(fmt.get("duration", 0) or 0)
    out.leave(len(info.get("chapters", [])) - LIMITS["chapters"], "chapter")
    for c in info.get("chapters", [])[: LIMITS["chapters"]]:
        title = (c.get("tags") or {}).get("title") or None
        t0, t1 = float(c.get("start_time", 0)), float(c.get("end_time", 0))
        out.add("chapter", title, m, {"t0": t0, "t1": t1}, title or f"{t0}-{t1}", sig=f"chapter {title or ''} {t0:.1f}-{t1:.1f}s".strip(), ordinal="chapter")
    for s in info.get("streams", []):
        keep = {k: s.get(k) for k in ("codec_type", "codec_name", "width", "height", "sample_rate", "channels", "duration", "r_frame_rate") if s.get(k) is not None}
        st = out.add("stream", None, m, {"index": s.get("index"), **keep}, json.dumps(keep, sort_keys=True), sig=f"stream {keep.get('codec_type')} {keep.get('codec_name')}", ordinal="stream")
        if s.get("codec_type") == "subtitle":
            found = cues(path, s.get("index"))
            if found is None:
                out.left.append(f"the subtitles of stream {s.get('index')} ({s.get('codec_name')}: no text in the file)")
            out.leave(len(found or []) - LIMITS["cues"], "subtitle cue")
            for t0, t1, text in (found or [])[: LIMITS["cues"]]:
                out.add("cue", None, st, {"stream": s.get("index"), "t0": t0, "t1": t1, "cue": True}, text, sig=f"cue {t0:.1f}s {text[:60]}", ordinal="cue")
        elif s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1:
            if duration <= SCENES_MAX_SECONDS:
                found = scenes(path, s.get("index"), duration)
                if found is None:
                    out.left.append("its scenes (the picture could not be decoded)")
                out.leave(len(found or []) - LIMITS["scenes"], "scene")
                for t0, t1, ahash in (found or [])[: LIMITS["scenes"]]:
                    out.add("scene", None, st, {"stream": s.get("index"), "t0": t0, "t1": t1}, ahash, sig=f"scene {t0:.1f}-{t1:.1f}s", norm=ahash, ordinal="scene")
            else:
                # a long video: its scenes are not cut up front (a time range is read when asked)
                out.left.append(f"its scenes (longer than {SCENES_MAX_SECONDS // 60} minutes: ask for a time range)")
    speech = sum(1 for s in info.get("streams", []) if s.get("codec_type") == "audio")
    if speech:
        out.left.append("what is said or heard in it (no transcript is made here)")
    return *out.done(), 0


SCENES_MAX_SECONDS = 300
TIME = re.compile(r"(?:(\d+):)?(\d+):(\d+)[.,](\d+)")


def _secs(t):
    m = TIME.match(t.strip())
    return (int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 10 ** len(m.group(4))) if m else None


def cues(path, index):
    """A subtitle stream's cues: [(t0, t1, text)] (its own text, read from the container; nothing is decoded)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", f"0:{index}", "-f", "webvtt", "-"], capture_output=True, timeout=120)
    if r.returncode != 0:
        return None
    out = []
    for block in re.split(r"\n\s*\n", r.stdout.decode("utf-8", "replace")):
        lines = block.strip().splitlines()
        at = next((k for k, l in enumerate(lines) if "-->" in l), None)
        if at is None:
            continue
        a, b = lines[at].split("-->")[:2]
        t0, t1 = _secs(a), _secs(b.split()[0] if b.split() else b)
        text = re.sub(r"<[^>]+>", "", " ".join(lines[at + 1:])).strip()
        if t0 is not None and t1 is not None and text:
            out.append((round(t0, 3), round(t1, 3), text))
    return out


def scenes(path, index, duration):
    """Shots of a short video: [(t0, t1, ahash)], cut where the picture changes (a 160-pixel-wide decode); each named by the
    average hash of its first frame, which survives re-encoding and scaling."""
    vf = "scale=160:-2,select='eq(n\\,0)+gt(scene\\,0.3)',showinfo,scale=8:8:flags=area,format=gray"
    r = subprocess.run(["ffmpeg", "-v", "info", "-nostdin", "-i", path, "-map", f"0:{index}", "-an", "-vf", vf, "-fps_mode", "vfr", "-f", "rawvideo", "-"],
                       capture_output=True, timeout=300, env={**os.environ})
    if r.returncode != 0:
        return None
    times = [float(x) for x in re.findall(rb"pts_time:([0-9.]+)", r.stderr)]
    frames = [r.stdout[k:k + 64] for k in range(0, len(r.stdout) - 63, 64)]
    out = []
    for k, (t0, px) in enumerate(zip(times, frames)):
        t1 = times[k + 1] if k + 1 < len(times) else duration
        avg = sum(px) / 64
        out.append((round(t0, 3), round(t1, 3), "%016x" % int("".join("1" if p >= avg else "0" for p in px), 2)))
    return out


def media_extract(path, loc):
    """A time range's decoded content, as the md5 of its frames: what a pin on [t0, t1) compares, read only when asked."""
    if loc.get("cue"):  # a subtitle cue: its text, read again
        return " ".join(t for t0, t1, t in cues(path, loc["stream"]) if abs(t0 - loc["t0"]) < 0.002).encode() or None
    if "t0" not in loc:  # the whole file or one stream: its description, as parse gave it
        info = probe(path)
        if loc.get("index") is None:
            fmt = info.get("format", {})
            return json.dumps({k: fmt.get(k) for k in ("duration", "format_name", "bit_rate")}, sort_keys=True).encode()
        s = next((x for x in info.get("streams", []) if x.get("index") == loc["index"]), None)
        if s is None:
            return None
        keep = {k: s.get(k) for k in ("codec_type", "codec_name", "width", "height", "sample_rate", "channels", "duration", "r_frame_rate") if s.get(k) is not None}
        return json.dumps(keep, sort_keys=True).encode()
    args = ["ffmpeg", "-v", "error", "-nostdin", "-ss", str(loc["t0"]), "-to", str(loc["t1"]), "-i", path]
    if loc.get("stream") is not None:
        args += ["-map", f"0:{loc['stream']}"]
    r = subprocess.run(args + ["-f", "framemd5", "-"], capture_output=True, timeout=300)
    if r.returncode != 0:
        return None
    return b"\n".join(l for l in r.stdout.splitlines() if not l.startswith(b"#"))


PARSE = {"pdf": pdf, "docx": docx, "pptx": pptx, "xlsx": xlsx, "zip": zip_, "image": image}
EXTRACT = {"pdf": pdf_extract, "docx": docx_extract, "pptx": pptx_extract, "xlsx": xlsx_extract, "image": image_extract}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        q = json.loads(line)
        try:
            with open(q["path"], "rb") as f:
                data = f.read()
            if sha(data) != q["sha"]:
                out = {"id": q["id"], "items": [], "coverage": "outdated", "errors": 0, "why": "outdated"}
            elif q.get("op") == "extract":
                if q["kind"] == "media":
                    content = media_extract(q["path"], q["loc"])
                else:
                    content = EXTRACT[q["kind"]](data, q["loc"])
                out = {"id": q["id"], "content_b64": base64.b64encode(content).decode()} if content is not None else {"id": q["id"], "why": "gone"}
            else:
                items, coverage, left, errors = media(q["path"]) if q["kind"] == "media" else PARSE[q["kind"]](data)
                out = {"id": q["id"], "items": items, "coverage": coverage, "errors": errors, **({"error": left[:300]} if left else {})}
        except Locked as e:
            out = {"id": q["id"], "items": [], "coverage": "locked", "errors": 0, "error": str(e)[:300], "why": "locked"}
        except Refused as e:
            out = {"id": q["id"], "items": [], "coverage": "refused", "errors": 0, "error": str(e)[:300], "why": "refused"}
        except zipfile.BadZipFile as e:
            # an Office file that is not a zip: encrypted Office files are OLE containers; anything else is damaged
            locked = data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
            out = {"id": q["id"], "items": [], "coverage": "locked" if locked else "failed", "errors": 0 if locked else 1, "error": str(e)[:300], "why": "locked" if locked else "failed"}
        except ImportError as e:
            out = {"id": q["id"], "items": [], "coverage": "unavailable", "errors": 0, "error": str(e)[:300], "why": "unavailable"}
        except Exception as e:  # reported, never hidden
            out = {"id": q["id"], "items": [], "coverage": "failed", "errors": 1, "error": f"{type(e).__name__}: {e}"[:300], "why": "failed"}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
