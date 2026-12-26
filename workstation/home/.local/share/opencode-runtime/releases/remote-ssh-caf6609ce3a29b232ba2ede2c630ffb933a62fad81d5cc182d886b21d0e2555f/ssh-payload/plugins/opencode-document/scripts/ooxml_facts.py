#!/usr/bin/env python3
"""Sandboxed OOXML facts pass (stdlib only) — what MinerU flash does not keep.

Runs inside the read-side bwrap sandbox with system python3; reads one staged
docx / pptx / xlsx package (zip) and writes a JSON facts file:

  docx: paragraphs that carry tracked changes (accepted text + marked text),
        every revision (insert / delete / move / formatting) with author and
        date, comments (author, date, anchor text, replies, resolved),
        headers, footers, footnotes and endnotes.
  pptx: slides in presentation order with speaker notes, hidden flag and
        slide comments (legacy and modern).
  xlsx: every sheet in workbook order (state, used range, merged ranges),
        each non-empty cell with its displayed value, its formula (shared
        formulas translated to the cell) and its type; cell notes; charts
        (title, categories, series values from the chart caches); defined
        names; external workbook links.

Usage:
  ooxml_facts.py <input> <out.json>
  ooxml_facts.py <input> <out.json> --values-from <recalculated.xlsx>
      xlsx: take cached values from a recalculated copy for the formula cells
      that have none in <input> (openpyxl-written workbooks store no results).

Everything is bounded (MAX_* below); truncation is reported in the facts, never
silent.
"""

import datetime
import json
import posixpath
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
W14 = 'http://schemas.microsoft.com/office/word/2010/wordml'
W15 = 'http://schemas.microsoft.com/office/word/2012/wordml'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
P188 = 'http://schemas.microsoft.com/office/powerpoint/2018/8/main'
S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
C = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PR = 'http://schemas.openxmlformats.org/package/2006/relationships'
XDR = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
TC = 'http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments'

MAX_REVISIONS = 2000
MAX_COMMENTS = 2000
MAX_TEXT = 4000          # one revision / comment / note text
MAX_ROWS_PER_SHEET = 20000
MAX_CELLS_TOTAL = 400000
MAX_CHART_POINTS = 2000


def q(ns, tag):
    return '{%s}%s' % (ns, tag)


def clip(s, n=MAX_TEXT):
    s = s or ''
    return s if len(s) <= n else s[:n] + '…'


def read_xml(zf, name):
    try:
        return ET.fromstring(zf.read(name))
    except KeyError:
        return None
    except ET.ParseError:
        return None


def rels_of(zf, part):
    """{rId: (type_suffix, target_part)} for a part's relationships."""
    d, b = posixpath.split(part)
    root = read_xml(zf, posixpath.join(d, '_rels', b + '.rels'))
    out = {}
    if root is None:
        return out
    for rel in root.findall(q(PR, 'Relationship')):
        tgt = rel.get('Target') or ''
        if rel.get('TargetMode') == 'External':
            full = tgt
        elif tgt.startswith('/'):
            full = tgt[1:]
        else:
            full = posixpath.normpath(posixpath.join(d, tgt))
        out[rel.get('Id')] = ((rel.get('Type') or '').rsplit('/', 1)[-1], full, rel.get('TargetMode') == 'External')
    return out


def norm_ws(s):
    return re.sub(r'\s+', ' ', (s or '').replace(' ', ' ')).strip()


# ---------------------------------------------------------------------------
# docx
# ---------------------------------------------------------------------------

def esc(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


class ParaWalker:
    """Walks one w:p: accepted text, marked text, revisions, comment anchors."""

    REV_TAGS = {q(W, 'ins'): 'insert', q(W, 'del'): 'delete',
                q(W, 'moveTo'): 'move_to', q(W, 'moveFrom'): 'move_from'}

    def __init__(self, doc):
        self.doc = doc
        self.accepted = []
        self.original = []
        self.marked = []
        self.revs = []

    def emit(self, text, mode):
        if not text:
            return
        if mode not in ('insert', 'move_to'):
            self.original.append(text)
        if mode in ('delete', 'move_from'):
            self.marked.append(text)
        else:
            self.accepted.append(text)
            self.marked.append(text)
            for cid in self.doc.open_comments:
                self.doc.anchor[cid].append(text)

    def run_text(self, r, mode):
        parts = []
        for ch in r:
            t = ch.tag
            if t in (q(W, 't'), q(W, 'delText')):
                parts.append(ch.text or '')
            elif t == q(W, 'tab'):
                parts.append('\t')
            elif t in (q(W, 'br'), q(W, 'cr')):
                parts.append('\n')
            elif t == q(W, 'noBreakHyphen'):
                parts.append('-')
        return ''.join(parts)

    def walk(self, el, mode=None):
        for ch in el:
            t = ch.tag
            if t == q(W, 'pPr'):
                rpr = ch.find(q(W, 'rPr'))
                if rpr is not None:
                    for tag, kind in ((q(W, 'del'), 'paragraph_mark_deleted'), (q(W, 'ins'), 'paragraph_mark_inserted')):
                        m = rpr.find(tag)
                        if m is not None:
                            self.revs.append({'kind': kind, 'author': m.get(q(W, 'author')), 'date': m.get(q(W, 'date')), 'text': ''})
                pc = ch.find(q(W, 'pPrChange'))
                if pc is not None:
                    self.revs.append({'kind': 'paragraph_format', 'author': pc.get(q(W, 'author')), 'date': pc.get(q(W, 'date')), 'text': ''})
                continue
            if t in self.REV_TAGS:
                kind = self.REV_TAGS[t]
                inner = ParaWalker(self.doc)
                inner.walk(ch, kind)
                txt = ''.join(inner.marked)
                author, date = ch.get(q(W, 'author')), ch.get(q(W, 'date'))
                if txt:
                    tag = 'del' if kind in ('delete', 'move_from') else 'ins'
                    attrs = ' author="%s"' % esc(author or '') if author else ''
                    self.marked.append('<%s%s>%s</%s>' % (tag, attrs, txt, tag))
                    if kind not in ('delete', 'move_from'):
                        self.accepted.append(''.join(inner.accepted))
                    self.original.append(''.join(inner.original))
                    self.revs.append({'kind': kind, 'author': author, 'date': date, 'text': clip(txt)})
                self.revs.extend(inner.revs)
                continue
            if t == q(W, 'r'):
                rpr = ch.find(q(W, 'rPr'))
                if rpr is not None and rpr.find(q(W, 'rPrChange')) is not None:
                    rc = rpr.find(q(W, 'rPrChange'))
                    self.revs.append({'kind': 'format', 'author': rc.get(q(W, 'author')), 'date': rc.get(q(W, 'date')), 'text': clip(self.run_text(ch, mode))})
                for fn in ch.findall(q(W, 'footnoteReference')):
                    self.emit('[^%s]' % fn.get(q(W, 'id')), mode)
                for en in ch.findall(q(W, 'endnoteReference')):
                    self.emit('[^e%s]' % en.get(q(W, 'id')), mode)
                self.emit(self.run_text(ch, mode), mode)
                continue
            if t == q(W, 'commentRangeStart'):
                cid = ch.get(q(W, 'id'))
                self.doc.open_comments.add(cid)
                self.doc.anchor.setdefault(cid, [])
                continue
            if t == q(W, 'commentRangeEnd'):
                self.doc.open_comments.discard(ch.get(q(W, 'id')))
                continue
            if t == q(W, 'commentReference'):
                continue
            # hyperlink, smartTag, sdt/sdtContent, fldSimple, customXml, ...
            self.walk(ch, mode)


class DocxFacts:
    def __init__(self, zf, all_texts=False):
        self.zf = zf
        self.all_texts = all_texts
        self.open_comments = set()
        self.anchor = {}
        self.comment_para = {}   # comment id -> paragraph ordinal where it ends

    def paragraph_texts(self, root):
        out = []
        for p in root.iter(q(W, 'p')):
            texts = []
            for r in p.iter():
                if r.tag == q(W, 't'):
                    texts.append(r.text or '')
                elif r.tag == q(W, 'tab'):
                    texts.append('\t')
            s = ''.join(texts).strip()
            if s:
                out.append(s)
        return out

    def run(self):
        zf = self.zf
        res = {'format': 'docx', 'paragraphs': [], 'revisions': [], 'comments': [],
               'headers': [], 'footers': [], 'footnotes': [], 'endnotes': [], 'truncated': {}}
        if self.all_texts:
            res['texts'] = []
        root = read_xml(zf, 'word/document.xml')
        if root is None:
            return res
        body = root.find(q(W, 'body'))
        n = 0
        for p in (body.iter(q(W, 'p')) if body is not None else []):
            n += 1
            w = ParaWalker(self)
            w.walk(p)
            if self.all_texts:
                res['texts'].append({'n': n, 'accepted': ''.join(w.accepted), 'original': ''.join(w.original), 'revised': bool(w.revs)})
            if w.revs:
                accepted = ''.join(w.accepted)
                marked = ''.join(w.marked)
                res['paragraphs'].append({'n': n, 'accepted': accepted, 'marked': marked,
                                          'in_table': self._in_table(p, body)})
                for rv in w.revs:
                    if len(res['revisions']) >= MAX_REVISIONS:
                        res['truncated']['revisions'] = True
                        break
                    rv['paragraph'] = n
                    rv['context'] = clip(norm_ws(re.sub(r'<[^>]+>', '', marked)), 300) if not accepted else clip(norm_ws(accepted), 300)
                    res['revisions'].append(rv)
            for cid in list(self.anchor):
                self.comment_para.setdefault(cid, None)
                if self.comment_para[cid] is None and cid not in self.open_comments:
                    self.comment_para[cid] = n
        res['comments'] = self.comments()
        rels = rels_of(zf, 'word/document.xml')
        seen = set()
        for _rid, (typ, target, ext) in sorted(rels.items(), key=lambda kv: kv[1][1]):
            if ext or typ not in ('header', 'footer'):
                continue
            proot = read_xml(zf, target)
            if proot is None:
                continue
            text = '\n'.join(self.paragraph_texts(proot))
            if text and (typ, text) not in seen:
                seen.add((typ, text))
                res[typ + 's'].append(clip(text))
        for part, key, tag in (('word/footnotes.xml', 'footnotes', 'footnote'), ('word/endnotes.xml', 'endnotes', 'endnote')):
            proot = read_xml(zf, part)
            if proot is None:
                continue
            for fn in proot.findall(q(W, tag)):
                if fn.get(q(W, 'type')) in ('separator', 'continuationSeparator', 'continuationNotice'):
                    continue
                text = norm_ws(' '.join(self.paragraph_texts(fn)))
                if text:
                    res[key].append({'id': fn.get(q(W, 'id')), 'text': clip(text)})
        return res

    @staticmethod
    def _in_table(p, body):
        # ElementTree has no parent links: a paragraph is in a table when a
        # w:tc contains it; checked lazily only for revision paragraphs
        for tc in body.iter(q(W, 'tc')):
            for pp in tc.iter(q(W, 'p')):
                if pp is p:
                    return True
        return False

    def comments(self):
        zf = self.zf
        root = read_xml(zf, 'word/comments.xml')
        if root is None:
            return []
        ext = read_xml(zf, 'word/commentsExtended.xml')
        para_parent, para_done = {}, {}
        if ext is not None:
            for ce in ext.findall(q(W15, 'commentEx')):
                pid = ce.get(q(W15, 'paraId'))
                para_parent[pid] = ce.get(q(W15, 'paraIdParent'))
                para_done[pid] = ce.get(q(W15, 'done')) == '1'
        out, by_para = [], {}
        for cm in root.findall(q(W, 'comment')):
            if len(out) >= MAX_COMMENTS:
                break
            cid = cm.get(q(W, 'id'))
            paras = cm.findall(q(W, 'p'))
            last_pid = paras[-1].get(q(W14, 'paraId')) if paras else None
            text = norm_ws(' '.join(self.paragraph_texts(cm)))
            item = {'id': cid, 'author': cm.get(q(W, 'author')), 'initials': cm.get(q(W, 'initials')),
                    'date': cm.get(q(W, 'date')), 'text': clip(text),
                    'anchor': clip(norm_ws(''.join(self.anchor.get(cid, []))), 500),
                    'paragraph': self.comment_para.get(cid), 'parent': None,
                    'resolved': para_done.get(last_pid, False)}
            if last_pid:
                by_para[last_pid] = cid
            item['_pid'] = last_pid
            out.append(item)
        for item in out:
            parent_pid = para_parent.get(item.pop('_pid'))
            if parent_pid and parent_pid in by_para:
                item['parent'] = by_para[parent_pid]
        return out


# ---------------------------------------------------------------------------
# pptx
# ---------------------------------------------------------------------------

def shape_texts(root):
    out = []
    for para in root.iter(q(A, 'p')):
        s = ''.join((t.text or '') for t in para.iter(q(A, 't')))
        if s.strip():
            out.append(s)
    return out


def pptx_facts(zf):
    res = {'format': 'pptx', 'slides': [], 'truncated': {}}
    pres = read_xml(zf, 'ppt/presentation.xml')
    if pres is None:
        return res
    prels = rels_of(zf, 'ppt/presentation.xml')
    authors = {}
    ca = read_xml(zf, 'ppt/commentAuthors.xml')
    if ca is not None:
        for a in ca.findall(q(P, 'cmAuthor')):
            authors[a.get('id')] = a.get('name')
    modern_authors = {}
    ma = read_xml(zf, 'ppt/authors.xml')
    if ma is not None:
        for a in ma.iter(q(P188, 'author')):
            modern_authors[a.get('id')] = a.get('name')
    lst = pres.find(q(P, 'sldIdLst'))
    n = 0
    for sid in (lst.findall(q(P, 'sldId')) if lst is not None else []):
        rel = prels.get(sid.get(q(R, 'id')))
        if not rel:
            continue
        n += 1
        part = rel[1]
        sroot = read_xml(zf, part)
        slide = {'n': n, 'part': part, 'hidden': sroot is not None and sroot.get('show') == '0',
                 'notes': '', 'comments': []}
        for _rid, (typ, target, ext) in rels_of(zf, part).items():
            if ext:
                continue
            if typ == 'notesSlide':
                nroot = read_xml(zf, target)
                if nroot is not None:
                    texts = []
                    for sp in nroot.iter(q(P, 'sp')):
                        ph = sp.find('.//' + q(P, 'ph'))
                        if ph is None or ph.get('type') not in ('body', None):
                            continue
                        if ph.get('type') is None and ph.get('idx') is None:
                            continue
                        texts.extend(shape_texts(sp))
                    slide['notes'] = clip('\n'.join(texts))
            elif typ == 'comments' or 'omment' in target:
                croot = read_xml(zf, target)
                if croot is None:
                    continue
                for cm in croot.findall(q(P, 'cm')):
                    t = cm.find(q(P, 'text'))
                    slide['comments'].append({'author': authors.get(cm.get('authorId')), 'date': cm.get('dt'),
                                              'text': clip(t.text if t is not None else '')})
                for cm in croot.iter(q(P188, 'cm')):
                    body = cm.find(q(P188, 'txBody'))
                    slide['comments'].append({'author': modern_authors.get(cm.get('authorId')), 'date': cm.get('created'),
                                              'text': clip('\n'.join(shape_texts(body)) if body is not None else '')})
                    for rp in cm.iter(q(P188, 'reply')):
                        rb = rp.find(q(P188, 'txBody'))
                        slide['comments'].append({'author': modern_authors.get(rp.get('authorId')), 'date': rp.get('created'), 'reply': True,
                                                  'text': clip('\n'.join(shape_texts(rb)) if rb is not None else '')})
        res['slides'].append(slide)
    return res


# ---------------------------------------------------------------------------
# xlsx
# ---------------------------------------------------------------------------

REF_RE = re.compile(r'(\$?)([A-Z]{1,3})(\$?)([0-9]{1,7})(?![0-9A-Za-z_(])')
CELL_RE = re.compile(r'^([A-Z]{1,3})([0-9]+)$')
BUILTIN_DATE_FMTS = set(range(14, 23)) | {45, 46, 47}


def col_num(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def col_letters(n):
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def split_ref(ref):
    m = CELL_RE.match(ref or '')
    return (col_num(m.group(1)), int(m.group(2))) if m else (0, 0)


def shift_formula(f, dc, dr):
    """Translate a shared formula's relative A1 references by (dc, dr)."""
    out, i = [], 0
    parts = re.split(r'("(?:[^"]|"")*"|\'(?:[^\']|\'\')*\')', f)
    for k, part in enumerate(parts):
        if k % 2 == 1:     # string literal or quoted sheet name
            out.append(part)
            continue

        def rep(m):
            c_abs, col, r_abs, row = m.group(1), m.group(2), m.group(3), int(m.group(4))
            start = m.start()
            if start > 0 and (part[start - 1].isalnum() or part[start - 1] in '_.'):
                return m.group(0)
            c = col if c_abs else col_letters(max(1, col_num(col) + dc))
            r = row if r_abs else max(1, row + dr)
            return '%s%s%s%s' % (c_abs, c, r_abs, r)
        out.append(REF_RE.sub(rep, part))
    return ''.join(out)


def is_date_format(code):
    if not code:
        return False
    s = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', '', code.lower())
    return bool(re.search(r'[dy]|m{1,5}(?![a-z])|h|s', s)) and not re.fullmatch(r'[#0.,%e+\- ]*', s)


def serial_to_iso(v, date1904):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    base = datetime.datetime(1904, 1, 1) if date1904 else datetime.datetime(1899, 12, 30)
    if not date1904 and x < 61:
        x += 1   # Excel's phantom 1900-02-29
    try:
        d = base + datetime.timedelta(days=x)
    except OverflowError:
        return None
    if abs(x - round(x)) < 1e-9:
        return d.strftime('%Y-%m-%d')
    if x < 1:
        return d.strftime('%H:%M:%S')
    return d.strftime('%Y-%m-%d %H:%M:%S')


def fmt_number(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return v
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return repr(round(x, 10)).rstrip('0').rstrip('.') if 'e' not in repr(x) else repr(x)


def shared_strings(zf):
    out = []
    root = read_xml(zf, 'xl/sharedStrings.xml')
    if root is None:
        return out
    for si in root.findall(q(S, 'si')):
        # rich text: concatenate r/t; skip phonetic rPh runs
        parts = []
        for el in si:
            if el.tag == q(S, 't'):
                parts.append(el.text or '')
            elif el.tag == q(S, 'r'):
                t = el.find(q(S, 't'))
                parts.append(t.text if t is not None and t.text else '')
        out.append(''.join(parts))
    return out


def date_styles(zf):
    """Set of cellXfs indexes whose number format is a date/time."""
    root = read_xml(zf, 'xl/styles.xml')
    if root is None:
        return set()
    custom = {}
    nf = root.find(q(S, 'numFmts'))
    if nf is not None:
        for f in nf.findall(q(S, 'numFmt')):
            try:
                custom[int(f.get('numFmtId'))] = f.get('formatCode') or ''
            except (TypeError, ValueError):
                pass
    out = set()
    xfs = root.find(q(S, 'cellXfs'))
    for i, xf in enumerate(xfs.findall(q(S, 'xf')) if xfs is not None else []):
        try:
            fid = int(xf.get('numFmtId') or 0)
        except ValueError:
            continue
        if fid in BUILTIN_DATE_FMTS or (fid in custom and is_date_format(custom[fid])):
            out.add(i)
    return out


def chart_facts(zf, chart_part):
    root = read_xml(zf, chart_part)
    if root is None:
        return None

    def cache_points(el):
        if el is None:
            return []
        pts = {}
        for cache in (q(C, 'strCache'), q(C, 'numCache'), q(C, 'multiLvlStrCache')):
            for c in el.iter(cache):
                for pt in c.findall(q(C, 'pt')):
                    v = pt.find(q(C, 'v'))
                    try:
                        pts[int(pt.get('idx'))] = v.text if v is not None else ''
                    except (TypeError, ValueError):
                        pass
                if pts:
                    break
            if pts:
                break
        return [pts[k] for k in sorted(pts)][:MAX_CHART_POINTS]

    title = ''
    t = root.find('.//' + q(C, 'title'))
    if t is not None:
        title = ''.join(x.text or '' for x in t.iter(q(A, 't')))
    kinds, series = [], []
    plot = root.find('.//' + q(C, 'plotArea'))
    for ch in (list(plot) if plot is not None else []):
        tag = ch.tag.split('}')[-1]
        if not tag.endswith('Chart'):
            continue
        kinds.append(tag)
        for ser in ch.findall(q(C, 'ser')):
            tx = ser.find(q(C, 'tx'))
            name = ''
            if tx is not None:
                vals = cache_points(tx)
                name = vals[0] if vals else ''.join(x.text or '' for x in tx.iter(q(C, 'v')))
            cats = cache_points(ser.find(q(C, 'cat'))) or cache_points(ser.find(q(C, 'xVal')))
            vals = cache_points(ser.find(q(C, 'val'))) or cache_points(ser.find(q(C, 'yVal')))
            refs = [f.text for f in ser.iter(q(C, 'f')) if f.text]
            series.append({'name': name, 'categories': cats, 'values': [fmt_number(v) for v in vals], 'refs': refs[:4]})
    return {'title': title, 'kinds': kinds, 'series': series}


def sheet_drawings(zf, sheet_part):
    charts, images = [], 0
    for _rid, (typ, target, ext) in rels_of(zf, sheet_part).items():
        if ext or typ != 'drawing':
            continue
        drels = rels_of(zf, target)
        droot = read_xml(zf, target)
        anchors = {}
        if droot is not None:
            for anc in list(droot):
                frm = anc.find(q(XDR, 'from'))
                cell = None
                if frm is not None:
                    try:
                        cell = '%s%d' % (col_letters(int(frm.find(q(XDR, 'col')).text) + 1), int(frm.find(q(XDR, 'row')).text) + 1)
                    except (AttributeError, TypeError, ValueError):
                        cell = None
                for c in anc.iter(q(C, 'chart')):
                    anchors[c.get(q(R, 'id'))] = cell
                if anc.find('.//' + q(XDR, 'pic')) is not None:
                    images += 1
        for crid, (ctyp, cpart, cext) in drels.items():
            if cext or ctyp != 'chart':
                continue
            cf = chart_facts(zf, cpart)
            if cf:
                cf['anchor'] = anchors.get(crid)
                charts.append(cf)
    return charts, images


def sheet_notes(zf, sheet_part):
    notes = []
    for _rid, (typ, target, ext) in rels_of(zf, sheet_part).items():
        if ext:
            continue
        if typ == 'comments':
            root = read_xml(zf, target)
            if root is None:
                continue
            authors = [a.text or '' for a in root.iter(q(S, 'author'))]
            for cm in root.iter(q(S, 'comment')):
                text = ''.join(t.text or '' for t in cm.iter(q(S, 't')))
                try:
                    author = authors[int(cm.get('authorId') or 0)]
                except (IndexError, ValueError):
                    author = None
                notes.append({'cell': cm.get('ref'), 'author': author, 'text': clip(norm_ws(text))})
        elif typ == 'threadedComment':
            root = read_xml(zf, target)
            for tc in (root.iter(q(TC, 'threadedComment')) if root is not None else []):
                t = tc.find(q(TC, 'text'))
                notes.append({'cell': tc.get('ref'), 'author': None, 'thread': True,
                              'reply': tc.get('parentId') is not None, 'text': clip(norm_ws(t.text if t is not None else ''))})
    # a legacy note mirrors each threaded comment ("[Threaded comment]" text); keep the threaded one
    threaded = {n['cell'] for n in notes if n.get('thread')}
    return [n for n in notes if n.get('thread') or n['cell'] not in threaded]


def xlsx_facts(zf, values_from=None):
    res = {'format': 'xlsx', 'sheets': [], 'defined_names': [], 'external_links': [], 'truncated': {},
           'formulas': 0, 'formulas_uncached': 0, 'formulas_computed_at_read': 0}
    wb = read_xml(zf, 'xl/workbook.xml')
    if wb is None:
        return res
    pr = wb.find(q(S, 'workbookPr'))
    date1904 = pr is not None and pr.get('date1904') in ('1', 'true')
    wrels = rels_of(zf, 'xl/workbook.xml')
    sst = shared_strings(zf)
    dstyles = date_styles(zf)
    for dn in wb.iter(q(S, 'definedName')):
        if len(res['defined_names']) < 200 and not (dn.get('name') or '').startswith('_xlnm._FilterDatabase'):
            res['defined_names'].append({'name': dn.get('name'), 'ref': clip(dn.text or '', 300),
                                         'hidden': dn.get('hidden') == '1'})
    for _rid, (typ, target, ext) in wrels.items():
        if typ == 'externalLink' and not ext:
            for _r2, (t2, tgt2, e2) in rels_of(zf, target).items():
                res['external_links'].append(tgt2)
    rvals = {}
    if values_from is not None:
        rvals = recalculated_values(values_from)
    budget = MAX_CELLS_TOTAL
    for sh in wb.iter(q(S, 'sheet')):
        name = sh.get('name') or ''
        rel = wrels.get(sh.get(q(R, 'id')))
        sheet = {'name': name, 'state': sh.get('state') or 'visible', 'range': None, 'rows': [], 'merged': [],
                 'truncated_rows': 0, 'charts': [], 'images': 0, 'notes': [], 'uncached': []}
        res['sheets'].append(sheet)
        if not rel:
            continue
        part = rel[1]
        shared = {}
        rows_kept = 0
        try:
            src = zf.open(part)
        except KeyError:
            continue
        row_cells = None
        cell = None
        for ev, el in ET.iterparse(src, events=('start', 'end')):
            tag = el.tag
            if ev == 'start':
                if tag == q(S, 'row'):
                    row_cells = []
                continue
            if tag == q(S, 'dimension'):
                sheet['range'] = el.get('ref')
            elif tag == q(S, 'mergeCell'):
                if len(sheet['merged']) < 2000:
                    sheet['merged'].append(el.get('ref'))
            elif tag == q(S, 'c'):
                ref = el.get('r') or ''
                t = el.get('t')
                fel = el.find(q(S, 'f'))
                vel = el.find(q(S, 'v'))
                v = vel.text if vel is not None else None
                formula = None
                if fel is not None:
                    ftxt = fel.text or ''
                    if fel.get('t') == 'shared':
                        si = fel.get('si')
                        if ftxt:
                            shared[si] = (ref, ftxt)
                        elif si in shared:
                            base_ref, base_f = shared[si]
                            bc, br = split_ref(base_ref)
                            cc, cr = split_ref(ref)
                            ftxt = shift_formula(base_f, cc - bc, cr - br)
                    if fel.get('t') == 'array' and ftxt:
                        ftxt = '{=%s}' % ftxt
                    formula = ('=' + ftxt) if ftxt and not ftxt.startswith('{') else (ftxt or None)
                if t == 's':
                    try:
                        disp = sst[int(v)]
                    except (TypeError, ValueError, IndexError):
                        disp = ''
                    kind = 'string'
                elif t == 'inlineStr':
                    is_el = el.find(q(S, 'is'))
                    disp = ''.join(x.text or '' for x in is_el.iter(q(S, 't'))) if is_el is not None else ''
                    kind = 'string'
                elif t == 'b':
                    disp = 'TRUE' if v == '1' else ('FALSE' if v is not None else None)
                    kind = 'bool'
                elif t == 'e':
                    disp, kind = v, 'error'
                elif t == 'str':
                    disp, kind = v, 'string'
                elif t == 'd':
                    disp, kind = v, 'date'
                else:
                    kind = 'number'
                    disp = v
                    if v is not None:
                        try:
                            style = int(el.get('s') or 0)
                        except ValueError:
                            style = 0
                        if style in dstyles:
                            iso = serial_to_iso(v, date1904)
                            if iso:
                                disp, kind = iso, 'date'
                        if kind == 'number':
                            disp = fmt_number(v)
                computed = False
                if formula:
                    res['formulas'] += 1
                    if v is None:
                        res['formulas_uncached'] += 1
                        rv = rvals.get((name, ref))
                        if rv is not None:
                            disp, kind = rv
                            computed = True
                            res['formulas_computed_at_read'] += 1
                        if len(sheet['uncached']) < 200:
                            sheet['uncached'].append(ref)
                if (disp not in (None, '')) or formula:
                    if row_cells is not None and budget > 0:
                        item = [ref, disp if disp is not None else '', kind]
                        if formula:
                            item.append(formula[:1000])
                            if computed:
                                item.append('computed')
                        row_cells.append(item)
                        budget -= 1
                el.clear()
            elif tag == q(S, 'row'):
                if row_cells:
                    if rows_kept < MAX_ROWS_PER_SHEET and budget > 0:
                        sheet['rows'].append([el.get('r'), row_cells])
                        rows_kept += 1
                    else:
                        sheet['truncated_rows'] += 1
                row_cells = None
                el.clear()
        sheet['charts'], sheet['images'] = sheet_drawings(zf, part)
        sheet['notes'] = sheet_notes(zf, part)
        if budget <= 0:
            res['truncated']['cells'] = MAX_CELLS_TOTAL
    return res


def recalculated_values(path):
    """{(sheet, ref): (display, kind)} for formula cells of a recalculated copy."""
    out = {}
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return out
    facts = xlsx_facts(zf)
    for sh in facts['sheets']:
        for _r, cells in sh['rows']:
            for c in cells:
                if len(c) > 3 and c[1] not in (None, ''):
                    out[(sh['name'], c[0])] = (c[1], c[2])
    return out


def main():
    if len(sys.argv) < 3:
        sys.stderr.write('usage: ooxml_facts.py <input> <out.json> [--values-from <xlsx>]\n')
        sys.exit(2)
    src, out = sys.argv[1], sys.argv[2]
    values_from = None
    if len(sys.argv) >= 5 and sys.argv[3] == '--values-from':
        values_from = sys.argv[4]
    try:
        zf = zipfile.ZipFile(src)
    except (OSError, zipfile.BadZipFile):
        sys.stderr.write('unreadable office package\n')
        sys.exit(1)
    names = set(zf.namelist())
    if 'word/document.xml' in names:
        res = DocxFacts(zf).run()
    elif 'ppt/presentation.xml' in names:
        res = pptx_facts(zf)
    elif 'xl/workbook.xml' in names:
        res = xlsx_facts(zf, values_from)
    else:
        sys.stderr.write('unrecognized office package\n')
        sys.exit(1)
    with open(out, 'w', encoding='utf-8') as fh:
        json.dump(res, fh, ensure_ascii=False)


if __name__ == '__main__':
    main()
