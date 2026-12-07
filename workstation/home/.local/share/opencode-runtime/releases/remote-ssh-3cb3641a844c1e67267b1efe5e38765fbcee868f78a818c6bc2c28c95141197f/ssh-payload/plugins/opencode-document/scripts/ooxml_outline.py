#!/usr/bin/env python3
"""Sandboxed Office outline / structure extraction (stdlib only).

Runs inside the bwrap sandbox (system python3, /usr/bin/python3) with only the
job work dir bound in. Reads the staged docx/pptx/xlsx (zip archives) via
zipfile + ElementTree. No third-party packages, no network.

Usage:
  ooxml_outline.py <input> <output_json>            # write office structure JSON
  ooxml_outline.py <input> <output_json> <sheet>    # + emit that sheet's CSV on stdout

Output JSON:
  { "format": "docx"|"pptx"|"xlsx",
    "slides": [{"n": 1, "name": "..."}],           # pptx only (one page per slide)
    "sheets": [{"name": "Sheet1", "range": "A1:G42"}],  # xlsx only
    "titles": [{"level": 1, "text": "..."}] }      # docx only (Heading/outline styles)

CSV mode: one row per sheet row; cells resolved via shared strings / inline
strings / raw values; missing cells are emitted empty (columns kept in order).
"""

import csv
import io
import json
import sys
import zipfile

W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
A_NS = 'http://schemas.openxmlformats.org/drawingml/2006/main'
P_NS = 'http://schemas.openxmlformats.org/presentationml/2006/main'
SP_NS = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
SS_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'

MAX_TITLES = 200
MAX_NAME_CHARS = 200


def q(ns, tag):
    return '{%s}%s' % (ns, tag)


def norm_text(s):
    return (s or '').replace('\x0b', ' ').replace('\r', ' ').strip()


def parse_col(ref):
    """'BC23' -> ('BC', 23); returns (colLetters, rowNumber)."""
    i = 0
    while i < len(ref) and ref[i].isalpha():
        i += 1
    letters = ref[:i].upper()
    try:
        row = int(ref[i:])
    except ValueError:
        row = 0
    return letters, row


def col_to_num(letters):
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def num_to_col(n):
    s = ''
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _norm_target(tgt):
    """Map a workbook rel Target to a zip entry path.

    Writers differ: openpyxl emits absolute targets
    ('/xl/worksheets/sheet1.xml'), others relative ('worksheets/sheet1.xml').
    Both must resolve to a zip entry (zip paths never start with '/').
    """
    t = (tgt or '').replace('\\', '/')
    if t.startswith('/'):
        t = t[1:]
    if not t.startswith('xl/'):
        t = 'xl/' + t
    return t


def docx_titles(zf):
    try:
        xml = zf.read('word/document.xml')
    except KeyError:
        return []
    root = __import__('xml.etree.ElementTree', fromlist=['ET']).fromstring(xml)
    out = []
    for p in root.iter(q(W_NS, 'p')):
        pPr = p.find(q(W_NS, 'pPr'))
        level = None
        style = None
        if pPr is not None:
            outline = pPr.find(q(W_NS, 'outlineLvl'))
            if outline is not None:
                try:
                    level = int(outline.get(q(W_NS, 'val'))) + 1
                except (TypeError, ValueError):
                    level = None
            pstyle = pPr.find(q(W_NS, 'pStyle'))
            if pstyle is not None:
                style = (pstyle.get(q(W_NS, 'val')) or '').lower()
        if level is None and style is not None and style.startswith('heading'):
            digits = ''.join(ch for ch in style[7:] if ch.isdigit())
            try:
                level = int(digits) if digits else 1
            except ValueError:
                level = 1
        if level is None:
            continue
        texts = [t.text or '' for t in p.iter(q(W_NS, 't'))]
        name = norm_text(''.join(texts))
        if not name:
            continue
        out.append({'level': min(max(level, 1), 9), 'text': name[:MAX_NAME_CHARS]})
        if len(out) >= MAX_TITLES:
            break
    return out


def pptx_slides(zf):
    import xml.etree.ElementTree as ET
    slide_names = []
    for name in sorted(nm for nm in zf.namelist() if nm.startswith('ppt/slides/slide') and nm.endswith('.xml')):
        num = name[len('ppt/slides/slide'):-len('.xml')]
        try:
            n = int(num)
        except ValueError:
            continue
        try:
            root = ET.fromstring(zf.read(name))
        except Exception:
            slide_names.append((n, 'Slide %d' % n))
            continue
        texts = [norm_text(t.text or '') for t in root.iter(q(A_NS, 't'))]
        first = next((t for t in texts if t), '')
        slide_names.append((n, first[:MAX_NAME_CHARS] or ('Slide %d' % n)))
    slide_names.sort(key=lambda x: x[0])
    return [{'n': n, 'name': nm} for n, nm in slide_names]


def xlsx_sheets(zf):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(zf.read('xl/workbook.xml'))
    rels_root = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
    targets = {}
    for rel in rels_root:
        targets[rel.get('Id')] = _norm_target(rel.get('Target') or '')
    out = []
    for sh in root.iter(q(SS_NS, 'sheet')):
        name = sh.get('name') or ''
        rid = sh.get(q(REL_NS, 'id'))
        tgt = targets.get(rid, '')
        rng = {'range': None}
        if tgt:
            try:
                sroot = ET.fromstring(zf.read(tgt))
                dims = sroot.find(q(SS_NS, 'dimension'))
                if dims is not None and dims.get('ref'):
                    rng['range'] = dims.get('ref')
            except KeyError:
                pass
        out.append({'name': name[:MAX_NAME_CHARS], **rng})
    return out


def sheet_csv(zf, sheet_name):
    """Return CSV text for one sheet (shared strings resolved)."""
    import xml.etree.ElementTree as ET
    shared = []
    try:
        sroot = ET.fromstring(zf.read('xl/sharedStrings.xml'))
        for si in sroot.findall(q(SS_NS, 'si')):
            shared.append(''.join(t.text or '' for t in si.iter(q(SS_NS, 't'))))
    except KeyError:
        pass
    # locate the sheet's XML part via workbook rels
    wroot = ET.fromstring(zf.read('xl/workbook.xml'))
    rels_root = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
    targets = {}
    for rel in rels_root:
        targets[rel.get('Id')] = _norm_target(rel.get('Target') or '')
    sxml = None
    for sh in wroot.iter(q(SS_NS, 'sheet')):
        if sh.get('name') == sheet_name:
            sxml = targets.get(sh.get(q(REL_NS, 'id')))
            break
    if not sxml:
        raise KeyError(sheet_name)
    root = ET.fromstring(zf.read(sxml))
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    for row in root.iter(q(SS_NS, 'row')):
        cells = {}
        maxcol = 0
        for c in row.findall(q(SS_NS, 'c')):
            ref = c.get('r') or ''
            letters, _ = parse_col(ref)
            col = col_to_num(letters) if letters else 0
            if col == 0:
                continue
            ctype = c.get('t')
            val = ''
            if ctype == 's':
                v = c.find(q(SS_NS, 'v'))
                try:
                    val = shared[int(v.text)] if v is not None and v.text else ''
                except (ValueError, IndexError):
                    val = ''
            elif ctype == 'inlineStr':
                is_el = c.find(q(SS_NS, 'is'))
                val = ''.join(t.text or '' for t in is_el.iter(q(SS_NS, 't'))) if is_el is not None else ''
            else:
                v = c.find(q(SS_NS, 'v'))
                val = v.text or '' if v is not None else ''
            cells[col] = (val or '').replace('\n', ' ')
            maxcol = max(maxcol, col)
        if cells:
            writer.writerow([cells.get(i, '') for i in range(1, maxcol + 1)])
        else:
            writer.writerow([])
    return buf.getvalue()


def main():
    if len(sys.argv) < 3:
        sys.stderr.write('usage: ooxml_outline.py <input> <out.json> [sheet]\n')
        sys.exit(2)
    src, out = sys.argv[1], sys.argv[2]
    sheet = sys.argv[3] if len(sys.argv) > 3 else None
    try:
        zf = zipfile.ZipFile(src)
    except (OSError, zipfile.BadZipFile):
        sys.stderr.write('unreadable office package: %s\n' % src)
        sys.exit(1)
    names = set(zf.namelist())
    result = {'format': None, 'slides': [], 'sheets': [], 'titles': []}
    if 'word/document.xml' in names:
        result['format'] = 'docx'
        result['titles'] = docx_titles(zf)
    elif 'ppt/presentation.xml' in names:
        result['format'] = 'pptx'
        result['slides'] = pptx_slides(zf)
    elif 'xl/workbook.xml' in names:
        result['format'] = 'xlsx'
        result['sheets'] = xlsx_sheets(zf)
    else:
        sys.stderr.write('unrecognized office package: %s\n' % src)
        sys.exit(1)
    with open(out, 'w', encoding='utf-8') as fh:
        json.dump(result, fh, ensure_ascii=False)
    if sheet is not None:
        try:
            sys.stdout.write(sheet_csv(zf, sheet))
        except KeyError:
            sys.stderr.write('sheet not found: %s\n' % sheet)
            sys.exit(3)


if __name__ == '__main__':
    main()
