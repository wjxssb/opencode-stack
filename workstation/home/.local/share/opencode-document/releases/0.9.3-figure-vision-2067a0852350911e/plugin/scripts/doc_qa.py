#!/usr/bin/env python3
"""Sandboxed output QA for document_author (stdlib only).

Every check reports detectable facts, never a guess:

  validate <pkg>                 OOXML package integrity: content types for
                                 every part, well-formed XML, relationship
                                 targets that exist, unique relationship ids,
                                 the main part; pptx slide list / layouts /
                                 chart axis ids; docx comment / footnote /
                                 numbering references; xlsx sheet parts and
                                 shared-string indexes.
  redline <baseline.docx> <out>  every text change of <out> against a clean
                                 <baseline> is a tracked change: rejecting
                                 all revisions of <out> must give back the
                                 baseline text, paragraph by paragraph.
  xlsx-lint <pkg>                formulas using functions this LibreOffice
                                 cannot compute (the formula check cannot
                                 verify them), newer functions written
                                 without the _xlfn. prefix (#NAME? in Excel),
                                 references into other workbooks.
  pptx-boxes <pkg>               text-bearing shape rectangles per slide in
                                 points (placeholders resolved through their
                                 layout and master, group transforms applied).
  layout <bbox.html> [boxes.json]  lint of a rendered PDF (pdftotext
                                 -bbox-layout): text beyond the page edge,
                                 words drawn over other words, and (pptx)
                                 text lines outside every text shape of
                                 their slide.

Output: one JSON object on stdout.
"""

import difflib
import json
import posixpath
import re
import sys
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

sys.path.insert(0, posixpath.dirname(posixpath.abspath(__file__)))
import ooxml_facts as F  # noqa: E402

CT = 'http://schemas.openxmlformats.org/package/2006/content-types'
PR = F.PR
W, P, A, C, S, R = F.W, F.P, F.A, F.C, F.S, F.R
q = F.q
MAX_ISSUES = 60
# 1 pt: sub-point contact between boxes is rounding of the 72-dpi text
# coordinates pdftotext reports, not a visible defect
TOL_PT = 1.0
EMU_PER_PT = 12700


def issues_add(lst, item):
    if len(lst) < MAX_ISSUES:
        lst.append(item)


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------

def validate(path):
    errors, warnings = [], []
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as e:
        return {'ok': False, 'errors': ['not a readable zip package: %s' % e], 'warnings': []}
    names = [n for n in zf.namelist() if not n.endswith('/')]
    nameset = set(names)
    if len(names) != len(nameset):
        issues_add(errors, 'duplicate zip entries (Office refuses the file)')
    if '[Content_Types].xml' not in nameset:
        return {'ok': False, 'errors': ['[Content_Types].xml missing'], 'warnings': []}
    defaults, overrides = {}, {}
    try:
        ct = ET.fromstring(zf.read('[Content_Types].xml'))
        for d in ct.findall(q(CT, 'Default')):
            defaults[(d.get('Extension') or '').lower()] = d.get('ContentType')
        for o in ct.findall(q(CT, 'Override')):
            overrides[(o.get('PartName') or '').lstrip('/')] = o.get('ContentType')
    except ET.ParseError as e:
        return {'ok': False, 'errors': ['[Content_Types].xml is not well-formed: %s' % e], 'warnings': []}
    for n in names:
        if n == '[Content_Types].xml':
            continue
        ext = n.rsplit('.', 1)[-1].lower() if '.' in n else ''
        if n not in overrides and ext not in defaults:
            issues_add(errors, 'part without a content type: /%s' % n)
    for pn in overrides:
        if pn not in nameset:
            issues_add(errors, 'content-type override for a missing part: /%s' % pn)
    parsed = {}
    for n in names:
        if n.endswith('.xml') or n.endswith('.rels'):
            try:
                parsed[n] = ET.fromstring(zf.read(n))
            except ET.ParseError as e:
                issues_add(errors, 'XML not well-formed: /%s (%s)' % (n, e))
    for n in names:
        if not n.endswith('.rels') or n not in parsed:
            continue
        ids = set()
        d = posixpath.dirname(posixpath.dirname(n))
        for rel in parsed[n].findall(q(PR, 'Relationship')):
            rid = rel.get('Id')
            if rid in ids:
                issues_add(errors, 'duplicate relationship id %s in /%s' % (rid, n))
            ids.add(rid)
            if rel.get('TargetMode') == 'External':
                continue
            tgt = rel.get('Target') or ''
            full = tgt[1:] if tgt.startswith('/') else posixpath.normpath(posixpath.join(d, tgt))
            if full not in nameset:
                issues_add(errors, 'relationship %s in /%s points at a missing part /%s' % (rid, n, full))
    root_rels = F.rels_of(zf, '')  # _rels/.rels
    main = [t for (typ, t, ext) in root_rels.values() if typ == 'officeDocument' and not ext]
    fmt = None
    if not main:
        issues_add(errors, 'no officeDocument relationship in /_rels/.rels')
    else:
        m = main[0]
        fmt = 'docx' if m.startswith('word/') else 'pptx' if m.startswith('ppt/') else 'xlsx' if m.startswith('xl/') else None
        if m not in nameset:
            issues_add(errors, 'main part /%s missing' % m)
    try:
        if fmt == 'pptx':
            validate_pptx(zf, parsed, errors, warnings)
        elif fmt == 'docx':
            validate_docx(zf, parsed, errors, warnings)
        elif fmt == 'xlsx':
            validate_xlsx(zf, parsed, errors, warnings)
    except Exception as e:  # a checker bug must not hide the package facts above
        issues_add(warnings, 'format checks incomplete: %s' % e)
    return {'ok': not errors, 'format': fmt, 'errors': errors, 'warnings': warnings, 'parts': len(names)}


def validate_pptx(zf, parsed, errors, warnings):
    pres = parsed.get('ppt/presentation.xml')
    if pres is None:
        return
    rels = F.rels_of(zf, 'ppt/presentation.xml')
    lst = pres.find(q(P, 'sldIdLst'))
    seen = set()
    for sid in (lst.findall(q(P, 'sldId')) if lst is not None else []):
        try:
            v = int(sid.get('id'))
        except (TypeError, ValueError):
            v = -1
        if v < 256 or v in seen:
            issues_add(errors, 'slide id %s is %s' % (sid.get('id'), 'duplicated' if v in seen else 'below 256'))
        seen.add(v)
        rel = rels.get(sid.get(q(R, 'id')))
        if not rel or rel[0] != 'slide':
            issues_add(errors, 'slide list entry %s has no slide relationship' % sid.get('id'))
            continue
        srels = F.rels_of(zf, rel[1])
        if not any(t == 'slideLayout' for (t, _p, _e) in srels.values()):
            issues_add(errors, '/%s has no slideLayout relationship' % rel[1])
    for n, root in parsed.items():
        if re.match(r'^(ppt|xl|word)/charts/chart[^/]*\.xml$', n):
            check_chart_axes(n, root, errors)


def check_chart_axes(name, root, errors):
    defined = {}
    for tag in ('valAx', 'catAx', 'dateAx', 'serAx'):
        for ax in root.iter(q(C, tag)):
            i = ax.find(q(C, 'axId'))
            if i is not None:
                defined[i.get('val')] = ax
    plot = root.find('.//' + q(C, 'plotArea'))
    for ch in (list(plot) if plot is not None else []):
        tag = ch.tag.split('}')[-1]
        if not tag.endswith('Chart') or tag in ('pieChart', 'pie3DChart', 'doughnutChart', 'ofPieChart'):
            continue
        for i in ch.findall(q(C, 'axId')):
            if i.get('val') not in defined:
                issues_add(errors, '/%s: %s references axis id %s that is not defined (PowerPoint/Excel drop the chart)' % (name, tag, i.get('val')))
    for axid, ax in defined.items():
        cross = ax.find(q(C, 'crossAx'))
        if cross is not None and cross.get('val') not in defined:
            issues_add(errors, '/%s: axis %s crosses undefined axis %s' % (name, axid, cross.get('val')))


def validate_docx(zf, parsed, errors, warnings):
    doc = parsed.get('word/document.xml')
    if doc is None:
        return
    comment_ids = set()
    cm = parsed.get('word/comments.xml')
    if cm is not None:
        comment_ids = {c.get(q(W, 'id')) for c in cm.findall(q(W, 'comment'))}
    starts, ends, refs = set(), set(), set()
    for el in doc.iter():
        t = el.tag
        if t == q(W, 'commentRangeStart'):
            starts.add(el.get(q(W, 'id')))
        elif t == q(W, 'commentRangeEnd'):
            ends.add(el.get(q(W, 'id')))
        elif t == q(W, 'commentReference'):
            refs.add(el.get(q(W, 'id')))
    for i in sorted((starts | ends | refs) - comment_ids):
        issues_add(errors, 'comment marker id %s has no comment in word/comments.xml' % i)
    for i in sorted(starts - ends):
        issues_add(errors, 'comment %s: commentRangeStart without commentRangeEnd' % i)
    for i in sorted(comment_ids - refs):
        issues_add(warnings, 'comment %s is not anchored in the document (no commentReference): invisible in Word' % i)
    for part, tag, ref in (('word/footnotes.xml', 'footnote', 'footnoteReference'), ('word/endnotes.xml', 'endnote', 'endnoteReference')):
        root = parsed.get(part)
        have = {n.get(q(W, 'id')) for n in root.findall(q(W, tag))} if root is not None else set()
        for el in doc.iter(q(W, ref)):
            if el.get(q(W, 'id')) not in have:
                issues_add(errors, '%s id %s has no %s in /%s' % (ref, el.get(q(W, 'id')), tag, part))
    num = parsed.get('word/numbering.xml')
    num_ids = {n.get(q(W, 'numId')) for n in num.findall(q(W, 'num'))} if num is not None else set()
    used = {el.get(q(W, 'val')) for el in doc.iter(q(W, 'numId'))} - {'0', None}
    for i in sorted(used - num_ids):
        issues_add(errors, 'numbering id %s used but not defined in word/numbering.xml' % i)


def validate_xlsx(zf, parsed, errors, warnings):
    wb = parsed.get('xl/workbook.xml')
    if wb is None:
        return
    rels = F.rels_of(zf, 'xl/workbook.xml')
    names = set()
    for sh in wb.iter(q(S, 'sheet')):
        nm = sh.get('name') or ''
        if nm.lower() in names:
            issues_add(errors, 'duplicate sheet name "%s"' % nm)
        names.add(nm.lower())
        if len(nm) > 31 or re.search(r'[\\/?*\[\]:]', nm):
            issues_add(errors, 'invalid sheet name "%s" (≤31 chars, none of \\ / ? * [ ] :)' % nm)
        if not rels.get(sh.get(q(R, 'id'))):
            issues_add(errors, 'sheet "%s" has no relationship to a worksheet part' % nm)
    sst = parsed.get('xl/sharedStrings.xml')
    count = len(sst.findall(q(S, 'si'))) if sst is not None else 0
    for n, root in parsed.items():
        if not re.match(r'^xl/worksheets/sheet[^/]*\.xml$', n):
            continue
        for c in root.iter(q(S, 'c')):
            if c.get('t') == 's':
                v = c.find(q(S, 'v'))
                try:
                    if v is None or int(v.text) >= count:
                        issues_add(errors, '%s cell %s: shared string index %s out of range (%d strings)' % (n, c.get('r'), v.text if v is not None else '?', count))
                except (TypeError, ValueError):
                    issues_add(errors, '%s cell %s: bad shared string index' % (n, c.get('r')))
    for n, root in parsed.items():
        if re.match(r'^xl/charts/chart[^/]*\.xml$', n):
            check_chart_axes(n, root, errors)


# ---------------------------------------------------------------------------
# redline
# ---------------------------------------------------------------------------

def norm(s):
    return re.sub(r'\s+', ' ', (s or '').replace(' ', ' ')).strip()


def redline(base_path, out_path):
    base = F.DocxFacts(zipfile.ZipFile(base_path), all_texts=True).run()
    out = F.DocxFacts(zipfile.ZipFile(out_path), all_texts=True).run()
    if base['revisions']:
        return {'checked': False, 'reason': 'the baseline already carries tracked changes'}
    if not out['revisions']:
        return {'checked': False, 'reason': 'the output has no tracked changes (not a redline)'}
    a = [norm(t['accepted']) for t in base['texts'] if norm(t['accepted'])]
    b = [norm(t['original']) for t in out['texts'] if norm(t['original'])]
    untracked = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if op == 'equal':
            continue
        issues_add(untracked, {'baseline': [F.clip(x, 240) for x in a[i1:i2][:3]], 'output_with_changes_rejected': [F.clip(x, 240) for x in b[j1:j2][:3]], 'op': op})
    return {'checked': True, 'ok': not untracked, 'untracked': untracked,
            'revisions': len(out['revisions']), 'authors': sorted({r['author'] for r in out['revisions'] if r.get('author')})}


# ---------------------------------------------------------------------------
# xlsx lint
# ---------------------------------------------------------------------------

# Excel stores functions newer than 2007 with a prefix; openpyxl writes the
# formula text verbatim, so a bare name opens as #NAME? in Excel
NEEDS_PREFIX = {
    'CONCAT', 'TEXTJOIN', 'IFS', 'SWITCH', 'MAXIFS', 'MINIFS', 'IFNA', 'XOR', 'DAYS', 'ISOWEEKNUM',
    'XLOOKUP', 'XMATCH', 'FILTER', 'SORT', 'SORTBY', 'UNIQUE', 'SEQUENCE', 'RANDARRAY', 'LET', 'LAMBDA',
    'TEXTBEFORE', 'TEXTAFTER', 'TEXTSPLIT', 'VSTACK', 'HSTACK', 'TOCOL', 'TOROW', 'TAKE', 'DROP',
    'CHOOSEROWS', 'CHOOSECOLS', 'EXPAND', 'WRAPROWS', 'WRAPCOLS', 'STDEV.S', 'STDEV.P', 'VAR.S', 'VAR.P',
    'PERCENTILE.INC', 'PERCENTILE.EXC', 'QUARTILE.INC', 'QUARTILE.EXC', 'RANK.EQ', 'RANK.AVG', 'MODE.SNGL',
    'NORM.DIST', 'NORM.INV', 'FLOOR.MATH', 'CEILING.MATH', 'AGGREGATE',
}
# dynamic-array / lambda functions LibreOffice 24.2 cannot compute; the
# formula check leaves them unverified, and without dynamic-array metadata
# (openpyxl writes none) Excel shows only the top-left cell of a spill
NOT_COMPUTABLE = {
    'XLOOKUP', 'XMATCH', 'FILTER', 'SORT', 'SORTBY', 'UNIQUE', 'SEQUENCE', 'RANDARRAY', 'LET', 'LAMBDA',
    'TEXTBEFORE', 'TEXTAFTER', 'TEXTSPLIT', 'VSTACK', 'HSTACK', 'TOCOL', 'TOROW', 'TAKE', 'DROP',
    'CHOOSEROWS', 'CHOOSECOLS', 'EXPAND', 'WRAPROWS', 'WRAPCOLS', 'MAP', 'REDUCE', 'SCAN', 'BYROW', 'BYCOL', 'MAKEARRAY',
}
FUNC_RE = re.compile(r'(_xlfn\.|_xlws\.)?([A-Z][A-Z0-9]*(?:\.[A-Z0-9]+)*)\s*\(')


def xlsx_lint(path):
    facts = F.xlsx_facts(zipfile.ZipFile(path))
    bare, uncomputable, external = [], [], []
    for sh in facts['sheets']:
        for _r, cells in sh['rows']:
            for c in cells:
                if len(c) < 4 or not c[3]:
                    continue
                f = c[3]
                body = re.sub(r'"(?:[^"]|"")*"', '""', f)
                where = "%s!%s" % (sh['name'], c[0])
                for m in FUNC_RE.finditer(body):
                    prefix, name = m.group(1), m.group(2)
                    if name in NEEDS_PREFIX and not prefix:
                        issues_add(bare, {'cell': where, 'function': name, 'formula': F.clip(f, 200)})
                    if name in NOT_COMPUTABLE:
                        issues_add(uncomputable, {'cell': where, 'function': name})
                if re.search(r"\[\d+\]", body):
                    issues_add(external, {'cell': where, 'formula': F.clip(f, 200)})
    return {'formulas': facts['formulas'], 'bare_new_functions': bare, 'not_computable_here': uncomputable,
            'external_references': external, 'external_links': facts['external_links']}


# ---------------------------------------------------------------------------
# pptx text boxes
# ---------------------------------------------------------------------------

def _xfrm(el):
    x = el.find(q(A, 'xfrm'))
    if x is None:
        x = el.find(q(P, 'xfrm'))
    if x is None:
        return None
    off, ext = x.find(q(A, 'off')), x.find(q(A, 'ext'))
    if off is None or ext is None:
        return None
    try:
        return [int(off.get('x')), int(off.get('y')), int(ext.get('cx')), int(ext.get('cy'))], x
    except (TypeError, ValueError):
        return None


def _ph_key(sp):
    ph = sp.find('.//' + q(P, 'ph'))
    if ph is None:
        return None
    return (ph.get('type') or 'body', ph.get('idx'))


def _ph_rects(root):
    out = {}
    for sp in root.iter(q(P, 'sp')):
        k = _ph_key(sp)
        spPr = sp.find(q(P, 'spPr'))
        r = _xfrm(spPr) if spPr is not None else None
        if k and r:
            out.setdefault(('idx', k[1]), r[0]) if k[1] is not None else None
            out.setdefault(('type', k[0]), r[0])
    return out


def pptx_boxes(path):
    zf = zipfile.ZipFile(path)
    pres = F.read_xml(zf, 'ppt/presentation.xml')
    sz = pres.find(q(P, 'sldSz'))
    size = [int(sz.get('cx')) / EMU_PER_PT, int(sz.get('cy')) / EMU_PER_PT] if sz is not None else None
    rels = F.rels_of(zf, 'ppt/presentation.xml')
    slides = []
    lst = pres.find(q(P, 'sldIdLst'))
    for sid in (lst.findall(q(P, 'sldId')) if lst is not None else []):
        rel = rels.get(sid.get(q(R, 'id')))
        if not rel:
            continue
        part = rel[1]
        root = F.read_xml(zf, part)
        layout = master = {}
        for _rid, (t, target, ext) in F.rels_of(zf, part).items():
            if t == 'slideLayout':
                lroot = F.read_xml(zf, target)
                layout = _ph_rects(lroot) if lroot is not None else {}
                for _r2, (t2, tgt2, _e2) in F.rels_of(zf, target).items():
                    if t2 == 'slideMaster':
                        mroot = F.read_xml(zf, tgt2)
                        master = _ph_rects(mroot) if mroot is not None else {}
        boxes, unknown = [], 0
        tree = root.find('.//' + q(P, 'spTree')) if root is not None else None

        def walk(parent, tf):
            nonlocal unknown
            for el in parent:
                tag = el.tag
                if tag == q(P, 'grpSp'):
                    gp = el.find(q(P, 'grpSpPr'))
                    x = gp.find(q(A, 'xfrm')) if gp is not None else None
                    sub = tf
                    if x is not None and x.find(q(A, 'chOff')) is not None:
                        try:
                            off, ext = x.find(q(A, 'off')), x.find(q(A, 'ext'))
                            choff, chext = x.find(q(A, 'chOff')), x.find(q(A, 'chExt'))
                            sx = int(ext.get('cx')) / max(1, int(chext.get('cx')))
                            sy = int(ext.get('cy')) / max(1, int(chext.get('cy')))
                            sub = (tf[0] + (int(off.get('x')) - int(choff.get('x')) * sx) * tf[2], tf[1] + (int(off.get('y')) - int(choff.get('y')) * sy) * tf[3], tf[2] * sx, tf[3] * sy)
                        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
                            unknown += 1
                            continue
                    walk(el, sub)
                    continue
                has_text = tag == q(P, 'graphicFrame') or (tag == q(P, 'sp') and any((t.text or '').strip() for t in el.iter(q(A, 't'))))
                if not has_text:
                    continue
                pr = el.find(q(P, 'spPr')) if tag == q(P, 'sp') else el
                r = _xfrm(pr) if pr is not None else None
                rect = r[0] if r else None
                if rect is None and tag == q(P, 'sp'):
                    k = _ph_key(el)
                    if k:
                        rect = (layout.get(('idx', k[1])) if k[1] is not None else None) or layout.get(('type', k[0])) \
                            or (master.get(('idx', k[1])) if k[1] is not None else None) or master.get(('type', k[0]))
                if rect is None:
                    unknown += 1
                    continue
                x0 = tf[0] + rect[0] * tf[2]
                y0 = tf[1] + rect[1] * tf[3]
                boxes.append([x0 / EMU_PER_PT, y0 / EMU_PER_PT, (x0 + rect[2] * tf[2]) / EMU_PER_PT, (y0 + rect[3] * tf[3]) / EMU_PER_PT])
        if tree is not None:
            walk(tree, (0, 0, 1, 1))
        slides.append({'boxes': boxes, 'unknown': unknown})
    return {'size': size, 'slides': slides}


# ---------------------------------------------------------------------------
# layout lint over pdftotext -bbox-layout
# ---------------------------------------------------------------------------

def parse_bbox(path):
    txt = open(path, encoding='utf-8', errors='replace').read()
    txt = re.sub(r'<!DOCTYPE[^>]*>', '', txt)
    txt = re.sub(r'\sxmlns="[^"]*"', '', txt, count=1)
    root = ET.fromstring(txt)
    pages = []
    for pg in root.iter('page'):
        w, h = float(pg.get('width')), float(pg.get('height'))
        lines, words = [], []
        for ln in pg.iter('line'):
            ws = [(x.text or '', [float(x.get('xMin')), float(x.get('yMin')), float(x.get('xMax')), float(x.get('yMax'))]) for x in ln.iter('word')]
            text = ' '.join(t for t, _b in ws).strip()
            if not text:
                continue
            lines.append({'box': [float(ln.get('xMin')), float(ln.get('yMin')), float(ln.get('xMax')), float(ln.get('yMax'))], 'text': text, 'words': ws})
            words.extend(ws)
        pages.append({'size': [w, h], 'lines': lines, 'words': words})
    return pages


def inter(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])


# Colour emoji reach pdftotext as Type 3 glyphs (typst and LibreOffice both
# embed NotoColorEmoji that way) and get a box built from the Type 3 font
# bbox: measured 2.92 em tall and 1.25 em wide per glyph (32.1 x 13.7 pt at
# 11 pt), reaching ~1.4 em above the text it sits with -- into the line
# above, which the overlap test then reports (17 of 24 pages of one clean
# typst PDF). Such a box is clamped to the text line before the test. Only a
# word made of symbols qualifies, and only when its box is much taller than
# that text (emoji: 2.0-2.9x; same-size glyphs ~1x) AND much taller than one
# glyph is wide (emoji: 2.34; an ordinary symbol, even a 40 pt star, ~1-1.6):
# headings and other large glyphs keep their real boxes.
TALL_SYMBOL_RATIO = 1.6
TALL_SYMBOL_ASPECT = 1.8
# what emoji sequences are built from besides the pictographs themselves:
# ZWJ, text/emoji variation selectors, combining keycap
SYMBOL_JOINERS = {'‍', '︎', '️', '⃣'}


def symbol_glyphs(text):
    """Number of pictograph/symbol characters (category So) when `text` is
    made of nothing else (skin-tone modifiers, joiners, selectors and tag
    characters allowed); 0 otherwise."""
    n = 0
    for ch in text.strip():
        o = ord(ch)
        if ch in SYMBOL_JOINERS or 0xE0020 <= o <= 0xE007F or 0x1F3FB <= o <= 0x1F3FF:
            continue
        if unicodedata.category(ch) != 'So':
            return 0
        n += 1
    return n


def overlap_geometry(page):
    """Word boxes for the overlap test: page['words'] with the box of a
    tall-symbol word (see TALL_SYMBOL_RATIO) clamped to the vertical extent of
    the text it sits with -- the nearest word of its pdftotext line, else the
    nearest word beside it whose box lies within the symbol's height, else
    the page's median word height around the symbol's centre."""
    text_words = [w for w in page['words'] if not symbol_glyphs(w[0])]
    heights = sorted(b[3] - b[1] for _t, b in text_words)
    median = heights[len(heights) // 2] if heights else None

    def gap(a, b):  # horizontal distance between two boxes (< 0: they overlap)
        return max(a[0], b[0]) - min(a[2], b[2])

    def nearest(box, cands):
        cands = [c for c in cands if gap(box, c[1]) >= -TOL_PT]
        return min(cands, key=lambda c: gap(box, c[1]))[1] if cands else None

    clamped = {}
    for ln in page['lines']:
        mates = [w for w in ln.get('words', []) if not symbol_glyphs(w[0])]
        for t, b in ln.get('words', []):
            n = symbol_glyphs(t)
            if not n:
                continue
            h, glyph_w = b[3] - b[1], (b[2] - b[0]) / n
            ref = nearest(b, mates)
            if ref is None:
                beside = [w for w in text_words if w[1][1] >= b[1] - TOL_PT and w[1][3] <= b[3] + TOL_PT
                          and gap(b, w[1]) <= 2 * glyph_w]
                ref = nearest(b, beside)
            if ref is not None:
                band = (ref[1], ref[3])
            elif median:
                cy = (b[1] + b[3]) / 2
                band = (cy - median / 2, cy + median / 2)
            else:
                continue
            if h > TALL_SYMBOL_RATIO * (band[1] - band[0]) and h > TALL_SYMBOL_ASPECT * glyph_w:
                clamped[id(b)] = [b[0], band[0], b[2], band[1]]
    return [(t, clamped.get(id(b), b)) for t, b in page['words']]


# CJK punctuation whose ink sits in one half of its em box (simplified-Chinese
# positions; centred marks leave a quarter em each side). CJK-aware layout --
# typst's consecutive-punctuation rule ("）。", "，“") and justification --
# squeezes that blank half away, so on one line the next word's box starts
# inside the mark's box while no ink touches (measured at 11 pt: "讲解：" +
# text 1.0-3.4 pt, "mSv）" + "。" 5.5 pt, "，" + "“" up to 8.1 pt).
CJK_BLANK_RIGHT = set('，。．、：；！？）」』】》〉〕〗］｝・')
CJK_BLANK_LEFT = set('（「『【《〈〔〖［｛・')
# curly quotes are fullwidth (and squeezable) only in CJK text; in Latin text
# they are narrow and an overlap there is real
CJK_QUOTE_CLOSE, CJK_QUOTE_OPEN = set('”’'), set('“‘')


def is_cjk(ch):
    o = ord(ch)
    return (0x3000 <= o <= 0x30FF or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF
            or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFFEF or 0x20000 <= o <= 0x3FFFF)


def cjk_punct_squeeze(a, w, dx):
    """True when a and w sit side by side on one line (same top and bottom, w
    after a) and overlap by no more than the blank halves of the CJK
    punctuation at their junction: half an em for a's last mark if its ink is
    on the left, half an em for w's first mark if its ink is on the right (see
    CJK_BLANK_*). Within that the two glyphs cannot touch."""
    ba, bw = a[1], w[1]
    if abs(ba[1] - bw[1]) > TOL_PT or abs(ba[3] - bw[3]) > TOL_PT:
        return False
    if bw[0] <= ba[0] or bw[2] <= ba[2]:
        return False
    ta, tw = a[0].strip(), w[0].strip()
    if not ta or not tw:
        return False
    # a curly quote is taken as CJK when a CJK character touches it on either side
    close_q = ta[-1] in CJK_QUOTE_CLOSE and ((len(ta) > 1 and is_cjk(ta[-2])) or is_cjk(tw[0]))
    open_q = tw[0] in CJK_QUOTE_OPEN and ((len(tw) > 1 and is_cjk(tw[1])) or is_cjk(ta[-1]))
    halves = (ta[-1] in CJK_BLANK_RIGHT or close_q) + (tw[0] in CJK_BLANK_LEFT or open_q)
    return halves > 0 and dx <= halves * min(_em(ta, ba), _em(tw, bw)) / 2 + TOL_PT


def _em(text, box):
    """One em for a word box: its height (= the font size for typst's CJK
    fonts; LibreOffice reports ascent+descent, 1.44 em), or less when the word
    is all CJK and its glyphs (1 em wide each) say so."""
    h = box[3] - box[1]
    return min(h, (box[2] - box[0]) / len(text)) if all(is_cjk(c) for c in text) else h


def overlapping_words(words):
    """Pairs of words whose boxes intersect (> TOL_PT both ways): glyphs
    drawn over glyphs. Words of one line do not intersect (except CJK
    punctuation squeezed by the layout, see cjk_punct_squeeze); pdftotext may
    merge two overlapping text boxes into one line, so the check is per word."""
    out = []
    ws = sorted(words[:5000], key=lambda w: w[1][0])
    active = []
    for w in ws:
        active = [a for a in active if a[1][2] > w[1][0] + TOL_PT]
        for a in active:
            dx, dy = inter(a[1], w[1])
            # word boxes span the font's full ascent+descent, so consecutive
            # lines with tight leading share a sliver of height; glyphs drawn
            # over glyphs share most of it (more than half of the smaller box)
            hmin = min(a[1][3] - a[1][1], w[1][3] - w[1][1])
            if dx > TOL_PT and dy > max(TOL_PT, hmin / 2) and not cjk_punct_squeeze(a, w, dx):
                out.append((a[0], w[0]))
                if len(out) >= MAX_ISSUES:
                    return out
        active.append(w)
    return out



def page_boundary_advisory(pages):
    """Geometric tail/head context, not proof that paragraphs should not flow."""
    rows = []
    count = min(20, max(0, len(pages) - 1))
    def body_lines(page):
        height = page['size'][1]
        result = []
        for line in page['lines']:
            text = line['text'].strip()
            footer = (line['box'][1] >= height * .92 and
                      re.fullmatch(r'(?:第\s*\d+\s*页(?:\s*/\s*共\s*\d+\s*页)?|\d+(?:\s*/\s*\d+)?)', text))
            if not footer:
                result.append(line)
        return sorted(result, key=lambda line: (line['box'][1], line['box'][0]))
    def context(lines):
        return [{'text': F.clip(line['text'], 160), 'box': line['box']} for line in lines]
    for index in range(count):
        tail, head = body_lines(pages[index]), body_lines(pages[index + 1])
        last = tail[-1]['text'].rstrip() if tail else ''
        continuation = bool(last and head and not re.search(r'[。！？.!?：:；;]\s*$', last))
        rows.append({'fromPage': index + 1, 'toPage': index + 2,
                     'tail': context(tail[-2:]), 'head': context(head[:2]),
                     'reviewSuggested': continuation,
                     'reason': 'TAIL_WITHOUT_SENTENCE_END_REVIEW_FLOW' if continuation else 'BOUNDARY_CONTEXT_ONLY'})
    return {'status': 'ADVISORY_AVAILABLE', 'basis': 'PDF_TEXT_GEOMETRY_NOT_PARAGRAPH_STRUCTURE',
            'visualReview': 'NOT_PERFORMED', 'checkedPairs': count,
            'totalPairs': max(0, len(pages) - 1), 'pairs': rows,
            'unreviewedPairs': max(0, len(pages) - 1 - count)}


def layout(bbox_path, boxes_path=None):
    pages = parse_bbox(bbox_path)
    boxes = json.load(open(boxes_path)) if boxes_path else None
    off_page, overlaps, outside = [], [], []
    for pi, pg in enumerate(pages, start=1):
        w, h = pg['size']
        lines = pg['lines']
        for ln in lines:
            b = ln['box']
            if b[0] < -TOL_PT or b[1] < -TOL_PT or b[2] > w + TOL_PT or b[3] > h + TOL_PT:
                issues_add(off_page, {'page': pi, 'text': F.clip(ln['text'], 80)})
        for a, b in overlapping_words(overlap_geometry(pg)):
            issues_add(overlaps, {'page': pi, 'a': F.clip(a, 40), 'b': F.clip(b, 40)})
        if boxes and pi <= len(boxes['slides']) and boxes.get('size'):
            sl = boxes['slides'][pi - 1]
            if sl['unknown'] == 0 and sl['boxes']:
                sx, sy = w / boxes['size'][0], h / boxes['size'][1]
                rects = [[r[0] * sx, r[1] * sy, r[2] * sx, r[3] * sy] for r in sl['boxes']]
                for ln in lines:
                    b = ln['box']
                    # line boxes include the font's ascent overshoot above the
                    # em box: test the line's vertical centre, and its
                    # horizontal extent, against the shape
                    cy = (b[1] + b[3]) / 2
                    if not any(r[1] <= cy <= r[3] and b[0] >= r[0] - TOL_PT and b[2] <= r[2] + TOL_PT for r in rects):
                        issues_add(outside, {'page': pi, 'text': F.clip(ln['text'], 80)})
    return {'pages': len(pages), 'off_page': off_page, 'overlapping_text': overlaps, 'text_outside_shape': outside if boxes else None, 'page_boundary_advisory': page_boundary_advisory(pages)}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'validate':
        out = validate(sys.argv[2])
    elif cmd == 'redline':
        out = redline(sys.argv[2], sys.argv[3])
    elif cmd == 'xlsx-lint':
        out = xlsx_lint(sys.argv[2])
    elif cmd == 'pptx-boxes':
        out = pptx_boxes(sys.argv[2])
    elif cmd == 'layout':
        out = layout(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    else:
        sys.stderr.write(__doc__)
        sys.exit(2)
    sys.stdout.write(json.dumps(out, ensure_ascii=False))


if __name__ == '__main__':
    main()
