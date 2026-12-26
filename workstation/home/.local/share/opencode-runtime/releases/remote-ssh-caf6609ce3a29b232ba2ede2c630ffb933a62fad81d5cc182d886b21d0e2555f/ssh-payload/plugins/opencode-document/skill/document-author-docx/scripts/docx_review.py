"""审阅式修改：修订（tracked changes）与批注。自写实现，由模型脚本 import 使用
（沙箱内 /skills/document-author-docx/scripts/docx_review.py）。

修订直接写 WordprocessingML：删除 = <w:del> 包住原 run（w:t 改为 w:delText），
插入 = <w:ins> 包住新 run；Word / WPS / LibreOffice 打开后可逐条接受或拒绝。
批注用 python-docx ≥ 1.2 的 Document.add_comment。

用法：
    import sys; sys.path.insert(0, "/skills/document-author-docx/scripts")
    import docx, docx_review as rv
    d = docx.Document("/in/合同.docx")
    rv.track_replace(d.paragraphs[3], "三十日", "十五日", author="审阅人")
    rv.add_comment(d, d.paragraphs[3], "付款期限已缩短，请确认。", author="审阅人")
    d.save("/out/合同-修订.docx")
"""
import copy
import datetime

from docx.oxml import OxmlElement
from docx.oxml.ns import qn

_OPAQUE = "￼"  # 非文本 run（图片、域、制表以外的对象）：匹配不能跨过它


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _next_id(part_element):
    ids = [int(v) for v in part_element.xpath("//@w:id") if str(v).lstrip("-").isdigit()]
    return (max(ids) + 1) if ids else 1


def _stamp(el, rev_id, author, date):
    el.set(qn("w:id"), str(rev_id))
    el.set(qn("w:author"), author)
    el.set(qn("w:date"), date)
    return el


def _run_text(r):
    """run 的纯文本；含非文本子元素（图片等）时返回 None（不可拆分）。"""
    out = []
    for child in r:
        if child.tag == qn("w:rPr"):
            continue
        if child.tag == qn("w:t"):
            out.append(child.text or "")
        elif child.tag == qn("w:tab"):
            out.append("\t")
        else:
            return None
    return "".join(out)


def _make_run(rpr, text, deleted=False):
    r = OxmlElement("w:r")
    if rpr is not None:
        r.append(copy.deepcopy(rpr))
    t = OxmlElement("w:delText" if deleted else "w:t")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = text
    r.append(t)
    return r


def track_replace(paragraph, old, new, author="Reviewer", date=None, count=1):
    """在段落内把 old 改为 new，记为修订（删除 old + 插入 new）。

    只处理段落的直接 run（超链接/域内部文字不改）；old 可以跨多个 run，
    新文字沿用 old 第一个字符所在 run 的格式。返回实际替换次数。
    new="" 即为修订式删除这段文字。
    """
    if not old:
        raise ValueError("old must be non-empty")
    date = date or _now()
    p = paragraph._p
    done = 0
    while done < count:
        runs = [r for r in p if r.tag == qn("w:r")]
        pieces = [(r, _run_text(r)) for r in runs]
        full = "".join(t if t is not None else _OPAQUE for _, t in pieces)
        at = full.find(old)
        if at < 0:
            break
        end = at + len(old)
        # 先确定受影响的 run（全部校验通过后才改动，失败时段落保持原样）
        affected = []
        pos = 0
        for r, t in pieces:
            length = len(t) if t is not None else 1
            s, e = pos, pos + length
            pos = e
            if e <= at or s >= end:
                continue
            if t is None:
                raise ValueError("the text to replace crosses a non-text object (image/field); nothing was changed")
            affected.append((r, t, s, e))
        # 在 old 的起止位置拆分 run，使匹配正好覆盖若干完整 run
        matched = []
        first_rpr = None
        for r, t, s, e in affected:
            rpr = r.find(qn("w:rPr"))
            if first_rpr is None:
                first_rpr = rpr
            a, b = max(at, s) - s, min(end, e) - s
            before, mid, after = t[:a], t[a:b], t[b:]
            anchor = r
            if before:
                left = _make_run(rpr, before)
                anchor.addprevious(left)
            dele = _stamp(OxmlElement("w:del"), _next_id(p.getroottree().getroot()), author, date)
            dele.append(_make_run(rpr, mid, deleted=True))
            anchor.addprevious(dele)
            matched.append(dele)
            if after:
                anchor.addprevious(_make_run(rpr, after))
            p.remove(anchor)
        if new:
            ins = _stamp(OxmlElement("w:ins"), _next_id(p.getroottree().getroot()), author, date)
            ins.append(_make_run(first_rpr, new))
            matched[-1].addnext(ins)
        done += 1
    return done


def track_insert_paragraph_after(paragraph, text, author="Reviewer", date=None, style=None):
    """在 paragraph 后插入一个新段落，整段记为修订插入。返回新段落。"""
    date = date or _now()
    root = paragraph._p.getroottree().getroot()
    new_p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    if style is not None:
        ps = OxmlElement("w:pStyle")
        ps.set(qn("w:val"), style)
        ppr.append(ps)
    rpr = OxmlElement("w:rPr")
    rpr.append(_stamp(OxmlElement("w:ins"), _next_id(root), author, date))  # 段落标记也是插入的
    ppr.append(rpr)
    new_p.append(ppr)
    ins = _stamp(OxmlElement("w:ins"), _next_id(root) + 1, author, date)
    ins.append(_make_run(None, text))
    new_p.append(ins)
    paragraph._p.addnext(new_p)
    from docx.text.paragraph import Paragraph
    return Paragraph(new_p, paragraph._parent)


def track_delete_paragraph(paragraph, author="Reviewer", date=None):
    """整段记为修订删除（文字与段落标记）。"""
    date = date or _now()
    p = paragraph._p
    root = p.getroottree().getroot()
    for r in [r for r in p if r.tag == qn("w:r")]:
        t = _run_text(r)
        dele = _stamp(OxmlElement("w:del"), _next_id(root), author, date)
        if t is None:  # 非文本对象整体移入 w:del
            r.addprevious(dele)
            dele.append(r)
            continue
        dele.append(_make_run(r.find(qn("w:rPr")), t, deleted=True))
        r.addprevious(dele)
        p.remove(r)
    ppr = p.get_or_add_pPr()
    rpr = ppr.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        ppr.append(rpr)
    rpr.append(_stamp(OxmlElement("w:del"), _next_id(root), author, date))


def add_comment(doc, target, text, author="Reviewer", initials="RV"):
    """给段落（或 run 列表）加批注。需要 python-docx ≥ 1.2。"""
    runs = target if isinstance(target, (list, tuple)) else list(target.runs)
    if not runs:
        runs = [target.add_run("")]
    if not hasattr(doc, "add_comment"):
        raise RuntimeError("comments need python-docx >= 1.2")
    return doc.add_comment(runs, text=text, author=author, initials=initials)


def list_revisions(doc):
    """列出正文里的修订：[{type, author, date, text}]。"""
    out = []
    body = doc.element.body
    for el in body.iter(qn("w:ins"), qn("w:del")):
        if el.getparent() is not None and el.getparent().tag == qn("w:rPr"):
            kind = "paragraph-insert" if el.tag == qn("w:ins") else "paragraph-delete"
            text = ""
        else:
            kind = "insert" if el.tag == qn("w:ins") else "delete"
            text = "".join((t.text or "") for t in el.iter(qn("w:t"), qn("w:delText")))
        out.append({"type": kind, "author": el.get(qn("w:author")), "date": el.get(qn("w:date")), "text": text})
    return out


def _unwrap(el):
    parent = el.getparent()
    for child in list(el):
        el.addprevious(child)
    parent.remove(el)


def accept_all(doc):
    """接受全部修订：删除内容移除，插入内容保留。"""
    body = doc.element.body
    for el in list(body.iter(qn("w:del"))):
        parent = el.getparent()
        if parent is not None and parent.tag == qn("w:rPr"):  # 被删除的段落标记：并入下一段
            p = parent.getparent().getparent()
            parent.remove(el)
            nxt = p.getnext()
            if nxt is not None and nxt.tag == qn("w:p"):
                for r in [c for c in p if c.tag != qn("w:pPr")]:
                    nxt.insert(1 if nxt.find(qn("w:pPr")) is not None else 0, r)
                p.getparent().remove(p)
            continue
        if parent is not None:
            parent.remove(el)
    for el in list(body.iter(qn("w:ins"))):
        parent = el.getparent()
        if parent is not None and parent.tag == qn("w:rPr"):
            parent.remove(el)
        elif parent is not None:
            _unwrap(el)


def reject_all(doc):
    """拒绝全部修订：插入内容移除，删除内容恢复。"""
    body = doc.element.body
    for el in list(body.iter(qn("w:ins"))):
        parent = el.getparent()
        if parent is not None and parent.tag == qn("w:rPr"):  # 插入的整段：移除
            p = parent.getparent().getparent()
            if p.getparent() is not None:
                p.getparent().remove(p)
            continue
        if parent is not None:
            parent.remove(el)
    for el in list(body.iter(qn("w:del"))):
        parent = el.getparent()
        if parent is not None and parent.tag == qn("w:rPr"):
            parent.remove(el)
            continue
        for t in el.iter(qn("w:delText")):
            t.tag = qn("w:t")
        if parent is not None:
            _unwrap(el)


# ---------------------------------------------------------------------------
# v3: whole-document replace, comment replies / resolve
# ---------------------------------------------------------------------------

def iter_paragraphs(doc):
    """正文段落 + 表格（含嵌套表格）单元格内段落，文档顺序。"""
    from docx.text.paragraph import Paragraph
    body = doc.element.body
    for p in body.iter(qn("w:p")):
        yield Paragraph(p, doc._body)


def track_replace_all(doc, old, new, author="Reviewer", date=None):
    """在整个文档（含表格）里把每处 old 改为 new，记为修订。返回替换次数。"""
    date = date or _now()
    n = 0
    for para in iter_paragraphs(doc):
        while old in "".join(_run_text(r) or _OPAQUE for r in para._p if r.tag == qn("w:r")):
            if not track_replace(para, old, new, author=author, date=date):
                break
            n += 1
    return n


W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
_EXT_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml"
_EXT_RT = "http://schemas.microsoft.com/office/2011/relationships/commentsExtended"


def _para_id(comment):
    """批注最后一段的 w14:paraId（没有就补一个）。"""
    import random
    ps = comment._comment_elm.findall(qn("w:p"))
    p = ps[-1]
    key = "{%s}paraId" % W14
    if not p.get(key):
        p.set(key, "%08X" % random.randint(1, 0x7FFFFFFF))
    return p.get(key)


def _comments_ext(doc):
    """commentsExtended 部件（没有就建）：回复关系与“已解决”状态存放处。"""
    from docx.opc.packuri import PackURI
    from docx.opc.part import XmlPart
    from docx.oxml import parse_xml
    main = doc.part
    for rel in main.rels.values():
        if rel.reltype == _EXT_RT:
            return rel.target_part
    xml = ('<w15:commentsEx xmlns:w15="%s" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
           'xmlns:w14="%s" mc:Ignorable="w14 w15"/>' % (W15, W14))
    part = XmlPart(PackURI("/word/commentsExtended.xml"), _EXT_CT, parse_xml(xml), main.package)
    main.relate_to(part, _EXT_RT)
    return part


def _comment_ex(doc, comment):
    part = _comments_ext(doc)
    pid = _para_id(comment)
    for ce in part.element.findall("{%s}commentEx" % W15):
        if ce.get("{%s}paraId" % W15) == pid:
            return ce
    from lxml import etree
    ce = etree.SubElement(part.element, "{%s}commentEx" % W15)
    ce.set("{%s}paraId" % W15, pid)
    ce.set("{%s}done" % W15, "0")
    return ce


def reply_comment(doc, parent, text, author="Reviewer", initials="RV"):
    """回复一条批注（Word 里显示为同一讨论串）。parent 是 add_comment 的返回值
    或 doc.comments 里的一条。返回新批注。"""
    runs = []
    # 回复锚定在父批注的同一段文字上：找到父批注的 commentReference 所在 run
    body = doc.element.body
    for ref in body.iter(qn("w:commentReference")):
        if ref.get(qn("w:id")) == str(parent.comment_id):
            from docx.text.run import Run
            runs = [Run(ref.getparent(), None)]
            break
    if not runs:
        raise ValueError("parent comment is not anchored in the document body")
    child = doc.add_comment(runs, text=text, author=author, initials=initials)
    _comment_ex(doc, parent)
    ce = _comment_ex(doc, child)
    ce.set("{%s}paraIdParent" % W15, _para_id(parent))
    return child


def resolve_comment(doc, comment, done=True):
    """把批注（讨论串）标记为已解决 / 重新打开。"""
    _comment_ex(doc, comment).set("{%s}done" % W15, "1" if done else "0")
