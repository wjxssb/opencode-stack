"""自写受审辅助：docx 标题/表格/样式。由模型脚本 import 使用
（沙箱内 /skills/document-author-docx/scripts/docx_helpers.py）。

用法（在 document_author 的 python 脚本内）：
    import sys
    sys.path.insert(0, "/skills/document-author-docx/scripts")
    import docx_helpers as dh
"""
import docx


def add_titled_table(doc, headers, rows, style="Table Grid"):
    tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
    tbl.style = style
    for c, h in enumerate(headers):
        tbl.rows[0].cells[c].text = str(h)
    for r, row in enumerate(rows, start=1):
        for c, v in enumerate(row):
            tbl.rows[r].cells[c].text = str(v)
    return tbl


def set_heading(doc, text, level=1):
    return doc.add_heading(text, level=level)


def add_kv_table(doc, pairs, style="Table Grid"):
    """两列键值表（参数表、清单常用）。pairs: [(键, 值), ...]"""
    tbl = doc.add_table(rows=len(pairs), cols=2)
    tbl.style = style
    for r, (k, v) in enumerate(pairs):
        tbl.rows[r].cells[0].text = str(k)
        tbl.rows[r].cells[1].text = str(v)
    return tbl


def set_cell(doc, table_index, row, col, text):
    """编辑已有文件：按索引定位表格单元格并改写（保留表样式）。"""
    tbl = doc.tables[table_index]
    tbl.rows[row].cells[col].text = str(text)
    return tbl


def add_picture_centered(doc, image_path, width_inches=5.0):
    """居中插入图片（图片经 inputs 传入，沙箱内路径 /in/名字.png）。"""
    p = doc.add_paragraph()
    p.alignment = 1  # WD_ALIGN_PARAGRAPH.CENTER
    p.add_run().add_picture(image_path, width=docx.shared.Inches(width_inches))
    return p


def set_core_properties(doc, title=None, author=None, subject=None):
    """写入文档元数据（文件-属性可见）。"""
    cp = doc.core_properties
    if title is not None:
        cp.title = str(title)
    if author is not None:
        cp.author = str(author)
    if subject is not None:
        cp.subject = str(subject)
    return cp


# ---------------------------------------------------------------------------
# v3: page setup, page numbers, TOC, footnotes, run merging
# ---------------------------------------------------------------------------
import copy as _copy

from docx.enum.section import WD_ORIENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn, nsdecls
from docx.shared import Cm

PAGE_SIZES_CM = {"A4": (21.0, 29.7), "A3": (29.7, 42.0), "A5": (14.8, 21.0), "Letter": (21.59, 27.94), "Legal": (21.59, 35.56)}


def set_page(doc, size="A4", landscape=False, margins_cm=2.0):
    """所有节：纸张、方向、页边距（厘米，单值或 (上, 右, 下, 左)）。"""
    w, h = PAGE_SIZES_CM[size]
    m = margins_cm if isinstance(margins_cm, (tuple, list)) else (margins_cm,) * 4
    for s in doc.sections:
        s.orientation = WD_ORIENT.LANDSCAPE if landscape else WD_ORIENT.PORTRAIT
        s.page_width, s.page_height = (Cm(h), Cm(w)) if landscape else (Cm(w), Cm(h))
        s.top_margin, s.right_margin, s.bottom_margin, s.left_margin = (Cm(x) for x in m)


def _field(paragraph, instr, placeholder=""):
    """在段落末尾插入一个域（PAGE / NUMPAGES / TOC …）。"""
    def fld(kind):
        r = OxmlElement("w:r")
        c = OxmlElement("w:fldChar")
        c.set(qn("w:fldCharType"), kind)
        r.append(c)
        return r
    paragraph._p.append(fld("begin"))
    r = OxmlElement("w:r")
    t = OxmlElement("w:instrText")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = " %s " % instr
    r.append(t)
    paragraph._p.append(r)
    paragraph._p.append(fld("separate"))
    if placeholder:
        paragraph.add_run(placeholder)
    paragraph._p.append(fld("end"))


def add_page_numbers(doc, template="第 {PAGE} 页 / 共 {NUMPAGES} 页", align="center"):
    """所有节页脚放页码。template 里 {PAGE} / {NUMPAGES} 变成域。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    import re as _re
    for s in doc.sections:
        p = s.footer.paragraphs[0] if s.footer.paragraphs else s.footer.add_paragraph()
        p.text = ""
        p.alignment = {"center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT, "left": WD_ALIGN_PARAGRAPH.LEFT}[align]
        for piece in _re.split(r"(\{PAGE\}|\{NUMPAGES\})", template):
            if piece == "{PAGE}":
                _field(p, "PAGE", "1")
            elif piece == "{NUMPAGES}":
                _field(p, "NUMPAGES", "1")
            elif piece:
                p.add_run(piece)


def add_toc(doc, levels="1-3", title="目录"):
    """插入目录域（按 Heading 1..n）。Word 打开时更新（已设 updateFields）；
    LibreOffice 渲染预览里目录可能为空，属正常。"""
    if title:
        doc.add_paragraph(title, style="TOC Heading" if "TOC Heading" in [s.name for s in doc.styles] else None)
    p = doc.add_paragraph()
    _field(p, 'TOC \\o "%s" \\h \\z \\u' % levels, "（右键 → 更新域 以生成目录）")
    settings = doc.settings.element
    if settings.find(qn("w:updateFields")) is None:
        uf = OxmlElement("w:updateFields")
        uf.set(qn("w:val"), "true")
        settings.append(uf)
    return p


_FOOTNOTES_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"
_FOOTNOTES_RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"


def _footnotes_part(doc):
    from docx.opc.packuri import PackURI
    from docx.opc.part import XmlPart
    main = doc.part
    for rel in main.rels.values():
        if rel.reltype == _FOOTNOTES_RT:
            return rel.target_part
    xml = ('<w:footnotes %s>'
           '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
           '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
           '</w:footnotes>') % nsdecls("w")
    part = XmlPart(PackURI("/word/footnotes.xml"), _FOOTNOTES_CT, parse_xml(xml), main.package)
    main.relate_to(part, _FOOTNOTES_RT)
    return part


def add_footnote(paragraph, text, doc):
    """在段落末尾加脚注引用，脚注正文为 text。返回脚注编号。"""
    part = _footnotes_part(doc)
    ids = [int(f.get(qn("w:id"))) for f in part.element.findall(qn("w:footnote"))]
    fid = max([0] + ids) + 1
    fn = parse_xml(
        '<w:footnote %s w:id="%d"><w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr>'
        '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:footnoteRef/></w:r>'
        '<w:r><w:t xml:space="preserve"> </w:t></w:r></w:p></w:footnote>' % (nsdecls("w"), fid))
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = text
    r.append(t)
    fn.find(qn("w:p")).append(r)
    part.element.append(fn)
    ref = parse_xml('<w:r %s><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:footnoteReference w:id="%d"/></w:r>' % (nsdecls("w"), fid))
    paragraph._p.append(ref)
    return fid


def merge_runs(doc):
    """合并每段中格式完全相同的相邻纯文字 run（Word 常把一句话拆成很多 run，
    合并后查找/替换更可靠）。不改变内容与渲染。返回合并掉的 run 数。"""
    merged = 0
    for p in doc.element.body.iter(qn("w:p")):
        prev = None
        for r in list(p):
            if r.tag != qn("w:r"):
                prev = None
                continue
            kids = [c for c in r if c.tag != qn("w:rPr")]
            if not kids or any(c.tag != qn("w:t") for c in kids):
                prev = None
                continue
            rpr = r.find(qn("w:rPr"))
            key = rpr.xml if rpr is not None else ""
            # proofing/revision-session marks do not change rendering
            key = key.replace(' w:rsidR', ' _').replace(' w:rsidRPr', ' _')
            if prev is not None and prev[1] == key:
                pt = prev[0].findall(qn("w:t"))[-1]
                pt.text = (pt.text or "") + "".join(c.text or "" for c in kids)
                pt.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                p.remove(r)
                merged += 1
            else:
                prev = (r, key)
    return merged
