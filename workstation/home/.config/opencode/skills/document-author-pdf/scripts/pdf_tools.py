"""PDF 表单与页面操作（自写）。沙箱内 /skills/document-author-pdf/scripts/pdf_tools.py。

    import sys; sys.path.insert(0, "/skills/document-author-pdf/scripts")
    import pdf_tools as pt

坐标约定：本模块对外一律用「页面左上角为原点、向下为 y 正、单位 pt」
（与 pdfplumber / 页面图片一致），内部再换成 PDF 的左下原点。

表单两种情况：
  1. 可填写表单（有 AcroForm 字段）：list_fields → fill_fields。
  2. 不可填写（扫描件、打印稿）：label_boxes / words 找到标签位置 →
     overlay_text 在标签右侧或下方写字 → check_overlay 核对不压字、不出页 →
     document_read {view:"image"} 看结果。拿不准位置时用 grid_image 生成带坐标网格的
     页面图（document_analyze 会把图片返回给模型）。
"""
import io
import re
import subprocess

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, BooleanObject

_CJK = re.compile(r"[⺀-鿿가-힯＀-￯]")


# ---------------------------------------------------------------------------
# fillable forms
# ---------------------------------------------------------------------------

def list_fields(path):
    """[{name, type, value, page, rect(左上原点), options, export}]。
    type: text | checkbox | radio | choice | signature | button。"""
    r = PdfReader(path)
    out = []
    for pi, page in enumerate(r.pages, start=1):
        h = float(page.mediabox.height)
        for a in page.get("/Annots") or []:
            a = a.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            field = a if "/T" in a else a.get("/Parent", {}).get_object() if a.get("/Parent") else a
            name = field.get("/T")
            parent = field.get("/Parent")
            while parent is not None:
                p = parent.get_object()
                if p.get("/T"):
                    name = "%s.%s" % (p.get("/T"), name)
                parent = p.get("/Parent")
            ft = field.get("/FT") or a.get("/FT")
            ff = int(field.get("/Ff", 0))
            kind = {"/Tx": "text", "/Ch": "choice", "/Sig": "signature"}.get(ft)
            export = None
            if ft == "/Btn":
                kind = "radio" if ff & (1 << 15) else "button" if ff & (1 << 16) else "checkbox"
                ap = a.get("/AP", {}).get("/N", {})
                states = [k for k in ap.keys() if k != "/Off"] if hasattr(ap, "keys") else []
                export = states[0] if states else "/Yes"
            x0, y0, x1, y1 = (float(v) for v in a.get("/Rect", [0, 0, 0, 0]))
            opts = field.get("/Opt")
            out.append({
                "name": str(name), "type": kind, "value": field.get("/V"), "page": pi,
                "rect": [round(x0, 1), round(h - y1, 1), round(x1, 1), round(h - y0, 1)],
                "options": [str(o[1] if isinstance(o, list) else o) for o in opts] if opts else None,
                "export": str(export) if export else None,
            })
    return out


def fill_fields(src, dst, values, flatten=False):
    """values: {字段名: 值}；复选框/单选给 True/False 或导出值（如 "/Yes"）。
    返回未找到的字段名列表。flatten=True 时把填好的内容固定为页面内容（不可再改）。
    含中文的文本值：表单自带字体通常没有中文字形，这些字段改为在字段位置直接写字
    （overlay，CID 字体）并移除该字段控件，保证任何阅读器都显示正确。"""
    fields = {f["name"]: f for f in list_fields(src)}
    missing = [k for k in values if k not in fields]
    cjk = {k: v for k, v in values.items() if k in fields and fields[k]["type"] in ("text", "choice") and _CJK.search(str(v))}
    r = PdfReader(src)
    w = PdfWriter(clone_from=r)
    for page in w.pages:
        upd = {}
        for k, v in values.items():
            f = fields.get(k)
            if not f or k in cjk:
                continue
            if f["type"] in ("checkbox", "radio"):
                upd[k.split(".")[-1]] = (f["export"] or "/Yes") if v is True else "/Off" if v is False else v
            else:
                upd[k.split(".")[-1]] = str(v)
        if upd:
            w.update_page_form_field_values(page, upd, auto_regenerate=False, flatten=flatten)
    if cjk:
        for pno, page in enumerate(w.pages, start=1):
            keep = []
            for a in page.get("/Annots") or []:
                o = a.get_object()
                if o.get("/Subtype") == "/Widget" and str(o.get("/T") or "") in {k.split(".")[-1] for k in cjk}:
                    continue
                keep.append(a)
            if page.get("/Annots") is not None:
                from pypdf.generic import ArrayObject
                page[NameObject("/Annots")] = ArrayObject(keep)
    w.set_need_appearances_writer(True)
    buf = io.BytesIO()
    w.write(buf)
    buf.seek(0)
    if cjk:
        items = []
        for k, v in cjk.items():
            x0, top, x1, bottom = fields[k]["rect"]
            size = min(11.0, max(6.0, (bottom - top) * 0.7))
            items.append({"page": fields[k]["page"], "x": x0 + 2, "y": top + (bottom - top - size) / 2 - 1, "text": str(v), "size": size})
        tmp = dst + ".tmp.pdf"
        with open(tmp, "wb") as fh:
            fh.write(buf.getvalue())
        overlay_text(tmp, dst, items)
        import os
        os.remove(tmp)
    else:
        with open(dst, "wb") as fh:
            fh.write(buf.getvalue())
    return missing


# ---------------------------------------------------------------------------
# non-fillable forms: find labels, write text on top
# ---------------------------------------------------------------------------

def words(path, page):
    """第 page 页（1 起）的词及位置：[{text, x0, top, x1, bottom}]（pt，左上原点）。"""
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        p = pdf.pages[page - 1]
        return [{"text": w["text"], "x0": round(w["x0"], 1), "top": round(w["top"], 1),
                 "x1": round(w["x1"], 1), "bottom": round(w["bottom"], 1)} for w in p.extract_words(keep_blank_chars=False)]


def label_boxes(path, page, labels):
    """找标签文字（如 "姓名"、"Date:"）的位置：{标签: [x0, top, x1, bottom] 或 None}。
    多词标签按行内相邻词拼接匹配。"""
    ws = words(path, page)
    out = {}
    for lab in labels:
        key = re.sub(r"\s+", "", lab)
        found = None
        for i in range(len(ws)):
            acc, box = "", None
            for j in range(i, min(i + 8, len(ws))):
                if j > i and abs(ws[j]["top"] - ws[i]["top"]) > 3:
                    break
                acc += ws[j]["text"]
                b = ws[j]
                box = [min(box[0], b["x0"]), min(box[1], b["top"]), max(box[2], b["x1"]), max(box[3], b["bottom"])] if box else [b["x0"], b["top"], b["x1"], b["bottom"]]
                if acc.replace(" ", "") .startswith(key) or key in acc.replace(" ", ""):
                    found = box
                    break
                if not key.startswith(acc.replace(" ", "")):
                    break
            if found:
                break
        out[lab] = found
    return out


_EMBED_CJK = [("WQYZenHei", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
              ("DroidSansFallback", "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", None)]


def _font_for(text, size):
    """中文：优先嵌入系统 TrueType 中文字体（任何阅读器都能显示）；没有时退回
    阅读器内置的 CID 字体 STSong-Light（不嵌入，依赖阅读器的亚洲字体包）。"""
    import os
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont
    if not _CJK.search(text):
        return "Helvetica"
    registered = pdfmetrics.getRegisteredFontNames()
    for name, path, idx in _EMBED_CJK:
        if name in registered:
            return name
        if os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont(name, path, subfontIndex=idx) if idx is not None else TTFont(name, path))
                return name
            except Exception:
                continue
    if "STSong-Light" not in registered:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light"


def overlay_text(src, dst, items):
    """在页面上写字。items: [{page, x, y, text, size=10, color="000000"}]，
    (x, y) 是文字左上角（pt，左上原点）。中文自动嵌入系统中文字体（文泉驿正黑）。"""
    from reportlab.pdfgen import canvas
    r = PdfReader(src)
    w = PdfWriter(clone_from=r)
    by_page = {}
    for it in items:
        by_page.setdefault(int(it["page"]), []).append(it)
    for pno, its in by_page.items():
        page = w.pages[pno - 1]
        pw, ph = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(pw, ph))
        for it in its:
            size = float(it.get("size", 10))
            font = _font_for(str(it["text"]), size)
            col = str(it.get("color", "000000")).lstrip("#")
            c.setFillColorRGB(*(int(col[k:k + 2], 16) / 255 for k in (0, 2, 4)))
            c.setFont(font, size)
            for li, line in enumerate(str(it["text"]).split("\n")):
                c.drawString(float(it["x"]), ph - float(it["y"]) - size * (1 + li * 1.2) * 0.86, line)
        c.save()
        buf.seek(0)
        page.merge_page(PdfReader(buf).pages[0])
    with open(dst, "wb") as fh:
        w.write(fh)


def text_width(text, size=10):
    """文字宽度（pt），用于检查写入内容是否放得下。"""
    from reportlab.pdfbase import pdfmetrics
    return pdfmetrics.stringWidth(str(text), _font_for(str(text), size), size)


def check_overlay(src, items):
    """写入前检查：每项的文字框是否出页、是否压到页面上已有的字、两项之间是否重叠。
    返回问题列表（空 = 通过）。"""
    problems = []
    boxes = []
    r = PdfReader(src)
    cache = {}
    for i, it in enumerate(items):
        pno = int(it["page"])
        page = r.pages[pno - 1]
        pw, ph = float(page.mediabox.width), float(page.mediabox.height)
        size = float(it.get("size", 10))
        lines = str(it["text"]).split("\n")
        box = [float(it["x"]), float(it["y"]), float(it["x"]) + max(text_width(l, size) for l in lines), float(it["y"]) + size * 1.2 * len(lines)]
        if box[0] < 0 or box[1] < 0 or box[2] > pw or box[3] > ph:
            problems.append("item %d (%r) runs off page %d" % (i, it["text"][:20], pno))
        if pno not in cache:
            cache[pno] = words(src, pno)
        for w in cache[pno]:
            if min(box[2], w["x1"]) - max(box[0], w["x0"]) > 0.5 and min(box[3], w["bottom"]) - max(box[1], w["top"]) > 0.5:
                problems.append("item %d (%r) covers existing text %r on page %d" % (i, it["text"][:20], w["text"], pno))
                break
        for j, (pj, bj) in enumerate(boxes):
            if pj == pno and min(box[2], bj[2]) - max(box[0], bj[0]) > 0.5 and min(box[3], bj[3]) - max(box[1], bj[1]) > 0.5:
                problems.append("items %d and %d overlap on page %d" % (j, i, pno))
        boxes.append((pno, box))
    return problems


def grid_image(src, page, out_png, step=50, scale=2.0):
    """把第 page 页渲染成 PNG 并画坐标网格（每 step pt 一条线，标注 pt 值，左上原点）。
    在 document_analyze 里保存到 /out/*.png，模型就能看图定位。"""
    import pypdfium2 as pdfium
    from PIL import ImageDraw
    pdf = pdfium.PdfDocument(src)
    img = pdf[page - 1].render(scale=scale).to_pil().convert("RGB")
    d = ImageDraw.Draw(img)
    w, h = img.size
    for v in range(0, int(w / scale) + 1, step):
        d.line([(v * scale, 0), (v * scale, h)], fill=(255, 0, 0), width=1)
        d.text((v * scale + 2, 2), str(v), fill=(255, 0, 0))
    for v in range(0, int(h / scale) + 1, step):
        d.line([(0, v * scale), (w, v * scale)], fill=(0, 0, 255), width=1)
        d.text((2, v * scale + 2), str(v), fill=(0, 0, 255))
    img.save(out_png)
    return out_png


# ---------------------------------------------------------------------------
# page operations
# ---------------------------------------------------------------------------

def merge(srcs, dst):
    w = PdfWriter()
    for s in srcs:
        w.append(s)
    with open(dst, "wb") as fh:
        w.write(fh)


def extract_pages(src, dst, pages):
    """pages: 1 起的页码列表，如 [1, 3, 4]。"""
    r = PdfReader(src)
    w = PdfWriter()
    for p in pages:
        w.add_page(r.pages[p - 1])
    with open(dst, "wb") as fh:
        w.write(fh)


def rotate(src, dst, degrees=90, pages=None):
    r = PdfReader(src)
    w = PdfWriter(clone_from=r)
    for i, p in enumerate(w.pages, start=1):
        if pages is None or i in pages:
            p.rotate(degrees)
    with open(dst, "wb") as fh:
        w.write(fh)


def watermark(src, dst, text, size=48, opacity=0.12, angle=45, color="808080"):
    """每页居中斜排水印（中英文均可）。"""
    from reportlab.pdfgen import canvas
    r = PdfReader(src)
    w = PdfWriter(clone_from=r)
    for page in w.pages:
        pw, ph = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(pw, ph))
        c.setFillColorRGB(*(int(color[k:k + 2], 16) / 255 for k in (0, 2, 4)), alpha=opacity)
        c.setFont(_font_for(text, size), size)
        c.translate(pw / 2, ph / 2)
        c.rotate(angle)
        c.drawCentredString(0, 0, text)
        c.save()
        buf.seek(0)
        page.merge_page(PdfReader(buf).pages[0])
    with open(dst, "wb") as fh:
        w.write(fh)


def repair(src, dst):
    """用 qpdf（pikepdf）重写结构：修复交叉引用表损坏等常见问题。"""
    import pikepdf
    with pikepdf.open(src) as pdf:
        pdf.save(dst)


def linearize(src, dst):
    """网页快速查看（线性化）。"""
    import pikepdf
    with pikepdf.open(src) as pdf:
        pdf.save(dst, linearize=True)


def encrypt(src, dst, user_password, owner_password=None, allow_print=True, allow_copy=False):
    """AES-256 加密。"""
    import pikepdf
    with pikepdf.open(src) as pdf:
        pdf.save(dst, encryption=pikepdf.Encryption(
            user=user_password, owner=owner_password or user_password, R=6,
            allow=pikepdf.Permissions(print_highres=allow_print, print_lowres=allow_print, extract=allow_copy)))


def decrypt(src, dst, password):
    import pikepdf
    with pikepdf.open(src, password=password) as pdf:
        pdf.save(dst)


def extract_images(src, out_dir, pages=None):
    """用 poppler pdfimages 取出原始图片（保留原格式）。返回文件列表。"""
    import os
    args = ["pdfimages", "-all"]
    if pages:
        args += ["-f", str(min(pages)), "-l", str(max(pages))]
    subprocess.run(args + [src, os.path.join(out_dir, "img")], check=True)
    return sorted(os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.startswith("img"))
