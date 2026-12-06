// document_convert (v3): one call for the conversions Claude's skills do with
// ad-hoc shell commands (soffice --convert-to, pandoc, pdf → text), plus two
// it has no path for: PDF → Word/Markdown through the page pipeline (layout
// tiers, OCR, tables kept), and scanned PDF/image → searchable PDF with an
// invisible text layer from the CPU OCR tier (Chinese included).
//
// Every conversion runs as a generated document_author script, so outputs get
// the same target-path chain, backup, loss guard and QA as authored files.
import fs from 'node:fs/promises';
import path from 'node:path';
import { TMP } from './paths.js';
import { DocError, mkdirp, newJobId } from './util.js';
import { LO_SOURCE_EXTS } from './formats.js';

// Every format LibreOffice opens (formats.js), plus the text formats its filters take
const LO_SOURCES = new Set([...LO_SOURCE_EXTS, 'csv', 'html', 'htm', 'txt']);
const PANDOC_FROM = { md: 'markdown', markdown: 'markdown', html: 'html', htm: 'html', rst: 'rst', tex: 'latex', epub: 'epub', odt: 'odt', docx: 'docx', org: 'org', txt: 'markdown' };
const PANDOC_TO = { md: 'gfm', html: 'html5', docx: 'docx', odt: 'odt', epub: 'epub3', rst: 'rst', tex: 'latex', txt: 'plain', rtf: 'rtf' };
const LO_FILTER = {
  pdf: 'pdf', docx: 'docx', odt: 'odt', rtf: 'rtf', xlsx: 'xlsx', ods: 'ods', pptx: 'pptx', odp: 'odp', html: 'html',
  csv: 'csv:Text - txt - csv (StarCalc):44,34,76,1',
};
// Images Pillow in the author sandbox opens (12.3: AVIF and JPEG 2000 compiled in; HEIF is not)
const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'tif', 'tiff', 'bmp', 'webp', 'gif', 'avif', 'jp2', 'j2k']);
export const CONVERT_TARGETS = ['pdf', 'docx', 'odt', 'md', 'html', 'txt', 'rtf', 'epub', 'xlsx', 'ods', 'csv', 'pptx', 'odp', 'searchable_pdf'];

/**
 * Which engine converts srcExt -> to. Returns {engine, note} or throws.
 * engines: lo | pandoc | pandoc_pdf | pipeline | ocr_pdf | sheet_csv
 */
export function planConversion(srcExt, to) {
  const s = srcExt.toLowerCase();
  if (!CONVERT_TARGETS.includes(to)) throw new DocError('INVALID_SPEC', `to must be one of ${CONVERT_TARGETS.join(', ')}`);
  if (to === 'searchable_pdf') {
    if (s === 'pdf' || IMAGE_EXTS.has(s)) return { engine: 'ocr_pdf' };
    throw new DocError('INVALID_SPEC', 'searchable_pdf needs a PDF or an image');
  }
  if (s === 'pdf') {
    if (['md', 'txt', 'html', 'docx', 'odt', 'epub', 'rtf'].includes(to)) return { engine: 'pipeline' };
    throw new DocError('INVALID_SPEC', `PDF converts to md, txt, html, docx, odt, epub, rtf or searchable_pdf (not ${to})`);
  }
  if (IMAGE_EXTS.has(s)) {
    if (to === 'pdf') return { engine: 'image_pdf' };
    throw new DocError('INVALID_SPEC', 'images convert to pdf or searchable_pdf (text: document_read on the image)');
  }
  if (to === 'csv' && ['xlsx', 'xlsm', 'xltx', 'xltm'].includes(s)) return { engine: 'sheet_csv' };
  const TEXTUAL = new Set(['md', 'markdown', 'html', 'htm', 'rst', 'tex', 'epub', 'org', 'txt']);
  if (to === 'pdf') {
    if (['md', 'markdown', 'rst', 'org', 'tex', 'epub'].includes(s)) return { engine: 'pandoc_pdf' };
    if (LO_SOURCES.has(s)) return { engine: 'lo' };
  } else if (TEXTUAL.has(s) && PANDOC_TO[to] && !(s === to)) {
    return { engine: 'pandoc' };
  } else if (['docx', 'odt'].includes(s) && ['md', 'html', 'txt', 'epub', 'rst', 'tex'].includes(to)) {
    return { engine: 'pandoc' };   // structure (headings, lists, tables, tracked changes) matters more than layout
  }
  if (LO_SOURCES.has(s) && LO_FILTER[to] && s !== to) return { engine: 'lo' };  // layout-preserving office conversions
  throw new DocError('INVALID_SPEC', `no conversion from .${s} to ${to}`);
}

const py = (s) => JSON.stringify(s);
// The body pandoc writes (-t typst, not --standalone) calls helpers that its
// own template defines. pandoc 3.11 emits `#divider()` for a thematic break
// (`---`) and its template polyfills `horizontalRule`/`divider` for typst <
// 0.15; without them typst 0.13 stops at "unknown variable: divider". The
// three names cover pandoc 3.1 (horizontalrule) through 3.11 (divider).
export const TYPST_PREAMBLE = [
  '#set page(paper: "a4", margin: 2cm, numbering: "1")',
  '#set text(font: ("Noto Serif CJK SC", "Noto Serif", "DejaVu Serif"), size: 11pt)',
  '#set par(justify: true, leading: 0.8em)',
  '#show heading: set text(font: ("Noto Sans CJK SC", "Noto Sans", "DejaVu Sans"))',
  '#show raw: set text(font: ("DejaVu Sans Mono", "Noto Sans Mono CJK SC"))',
  // narrow table cells: justified lines spread CJK text ("限 制 区") and
  // hyphenate Latin words ("Radia-tion"); ragged cells read normally
  '#show table.cell: set par(justify: false)',
  // list bullets from the Latin serif: the CJK serif's • is a small dot in a
  // full-width box (reads as "·" with a wide gap)
  '#set list(marker: ([•], [‣], [–]).map(m => text(font: ("Noto Serif", "DejaVu Serif"), m)))',
  '#let horizontalrule = align(center, line(length: 50%, stroke: 0.5pt))',
  '#let horizontalRule = horizontalrule',
  '#let divider(..args) = horizontalrule',
  '',
].join('\n');

export function scriptFor(plan, { inName, outName, to, fromExt, reference = null, sheet = null }) {
  const head = 'import subprocess, shutil, os, glob, json\n';
  const run = (argv) => `r = subprocess.run(${argv}, capture_output=True, text=True)\nif r.returncode:\n    raise SystemExit("converter failed: " + (r.stderr or r.stdout)[-800:])\n`;
  switch (plan.engine) {
    case 'lo': {
      const filter = LO_FILTER[to];
      const ext = to === 'csv' ? 'csv' : to;
      return head + run(`["soffice", "--headless", "-env:UserInstallation=file:///tmp/lo", "--convert-to", ${py(filter)}, "--outdir", "/tmp/o", ${py(`/in/${inName}`)}]`)
        + `src = glob.glob("/tmp/o/*." + ${py(ext)})\nif not src:\n    raise SystemExit("LibreOffice produced no ." + ${py(ext)} + ": " + r.stdout[-400:])\nshutil.move(src[0], ${py(`/out/${outName}`)})\n`;
    }
    case 'pandoc': {
      const args = ['pandoc', `/in/${inName}`, '-f', PANDOC_FROM[fromExt], '-t', PANDOC_TO[to], '-o', `/out/${outName}`, '--wrap=none'];
      if (fromExt === 'docx') args.push('--track-changes=all');
      if (['html', 'epub'].includes(to)) args.push('--standalone', '--embed-resources');
      if (reference && ['docx', 'odt'].includes(to)) args.push(`--reference-doc=/in/${reference}`);
      if (['md', 'html'].includes(to) && ['docx', 'odt', 'epub'].includes(fromExt)) args.push('--extract-media=/tmp/media');
      return head + run(py(args));
    }
    case 'pandoc_pdf':
      // body-only typst + our preamble: pandoc 3.11's standalone template
      // targets a newer typst than the pinned 0.13 compiler
      return head + run(py(['pandoc', `/in/${inName}`, '-f', PANDOC_FROM[fromExt] ?? 'markdown', '-t', 'typst', '-o', '/tmp/body.typ']))
        + `open("/tmp/doc.typ", "w").write(${py(TYPST_PREAMBLE)} + open("/tmp/body.typ").read())\n`
        + run(py(['typst', 'compile', '--root', '/', '--font-path', '/usr/share/fonts', '/tmp/doc.typ', `/out/${outName}`]));
    case 'pipeline':
      // /in/<inName> is the page-pipeline export rendered as HTML (see
      // pipelineHtml); md/txt are written by the tool directly
      return head + run(py(['pandoc', `/in/${inName}`, '-f', 'html', '-t', PANDOC_TO[to] ?? to, '-o', `/out/${outName}`, '--wrap=none', ...(reference && ['docx', 'odt'].includes(to) ? [`--reference-doc=/in/${reference}`] : [])]));
    case 'image_pdf':
      return head + `from PIL import Image\nim = Image.open(${py(`/in/${inName}`)})\nframes = []\ntry:\n    while True:\n        frames.append(im.convert("RGB").copy()); im.seek(im.tell() + 1)\nexcept EOFError:\n    pass\nframes[0].save(${py(`/out/${outName}`)}, save_all=True, append_images=frames[1:], resolution=float(im.info.get("dpi", (150, 150))[0]))\n`;
    case 'copy':
      return head + `shutil.copyfile(${py(`/in/${inName}`)}, ${py(`/out/${outName}`)})\n`;
    case 'ocr_pdf':
      return head + OCR_OVERLAY_PY + `\nmain(${py(`/in/${inName}`)}, "/in/ocr.json", ${py(`/out/${outName}`)}, ${py(fromExt)})\n`;
    default:
      throw new DocError('INTERNAL_ERROR', `unknown engine ${plan.engine}`);
  }
}

// Invisible OCR text layer (text render mode 3), one text object per OCR
// block: the block's text is split into as many lines as the block's height
// holds at a size that makes the lines span its width, each line scaled
// horizontally to the block width — selection and search land on the words
// the OCR block covers (block-level geometry is what MinerU basic returns).
const OCR_OVERLAY_PY = String.raw`
import io, math, re
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

CJK = re.compile(r"[⺀-鿿가-힯＀-￯]")
FONT = "Helvetica"
for name, path, idx in (("WQYZenHei", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0), ("DroidSansFallback", "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", None)):
    if os.path.exists(path):
        try:
            pdfmetrics.registerFont(TTFont(name, path, subfontIndex=idx) if idx is not None else TTFont(name, path))
            FONT = name
            break
        except Exception:
            pass

def split_lines(text, n):
    if n <= 1:
        return [text]
    widths = [pdfmetrics.stringWidth(ch, FONT, 1) or 0.5 for ch in text]
    total = sum(widths)
    out, cur, acc, k = [], "", 0.0, 1
    for ch, w in zip(text, widths):
        if acc + w > total * k / n and cur and len(out) < n - 1:
            # Latin text: break at the last space of the current line
            cut = cur.rfind(" ") if not CJK.search(cur[-1:]) else -1
            if cut > 0:
                out.append(cur[:cut]); cur = cur[cut + 1:]
            else:
                out.append(cur); cur = ""
            k += 1
        cur += ch; acc += w
    out.append(cur)
    return [x for x in out if x]

def overlay(pw, ph, blocks):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw, ph))
    for b in blocks:
        text = re.sub(r"\s+", " ", b["text"]).strip()
        if not text:
            continue
        l, t, r, bt = b["bbox"]
        x0, x1, y0, y1 = l * pw, r * pw, ph - bt * ph, ph - t * ph
        w, h = max(1.0, x1 - x0), max(1.0, y1 - y0)
        natural = pdfmetrics.stringWidth(text, FONT, 1)
        n = max(1, int(round(math.sqrt(max(natural, 1e-6) * h / w))))
        size = h / n
        for i, line in enumerate(split_lines(text, n)):
            lw = pdfmetrics.stringWidth(line, FONT, size) or 1.0
            to = c.beginText()
            to.setTextRenderMode(3)
            to.setFont(FONT, size)
            to.setHorizScale(100.0 * w / lw)
            to.setTextOrigin(x0, y1 - size * (i + 1) + size * 0.2)
            to.textOut(line)
            c.drawText(to)
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]

def main(src, ocr_json, dst, ext):
    ocr = json.load(open(ocr_json))
    if ext != "pdf":
        from PIL import Image
        im = Image.open(src).convert("RGB")
        tmp = "/tmp/img.pdf"
        im.save(tmp, resolution=float(im.info.get("dpi", (150, 150))[0]))
        src = tmp
    w = PdfWriter(clone_from=PdfReader(src))
    done = 0
    for item in ocr["pages"]:
        page = w.pages[item["page"] - 1]
        if int(page.get("/Rotate", 0) or 0) % 360:
            print("page %d is rotated; text layer skipped" % item["page"])
            continue
        pw, ph = float(page.mediabox.width), float(page.mediabox.height)
        page.merge_page(overlay(pw, ph, item["blocks"]))
        done += 1
    with open(dst, "wb") as fh:
        w.write(fh)
    print(json.dumps({"pages_with_text_layer": done}))
`;

const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const LOCATOR_LINE = /^\[doc:[0-9a-f]{16}\/tier:[a-z]+\/page:\d+(\/block:\d+)?\]$/;

/** Page-pipeline export (locator-headed markdown) -> clean markdown. */
export function pipelineMarkdown(spill) {
  return spill.split('\n').filter((l) => !LOCATOR_LINE.test(l.trim())).join('\n').replace(/\n{3,}/g, '\n\n').trim() + '\n';
}

/** Page-pipeline export -> HTML (headings, paragraphs, tables kept) for pandoc. */
export function pipelineHtml(spill, title) {
  const blocks = pipelineMarkdown(spill).split(/\n{2,}/);
  const body = blocks.map((b) => {
    const t = b.trim();
    if (!t) return '';
    if (/^<table[\s>]/i.test(t)) return t;
    const h = /^(#{1,6})\s+(.*)$/s.exec(t);
    if (h) return `<h${h[1].length}>${esc(h[2])}</h${h[1].length}>`;
    if (/^- /m.test(t) && t.split('\n').every((l) => /^- /.test(l))) return `<ul>${t.split('\n').map((l) => `<li>${esc(l.slice(2))}</li>`).join('')}</ul>`;
    return `<p>${esc(t).replace(/\n/g, '<br/>')}</p>`;
  }).join('\n');
  return `<!DOCTYPE html><html><head><meta charset="utf-8"><title>${esc(title)}</title></head><body>\n${body}\n</body></html>\n`;
}

/** A temp file the author script can take as an input (removed by the caller). */
export async function tempInput(name, content) {
  const dir = path.join(TMP, newJobId('conv'));
  await mkdirp(dir);
  const file = path.join(dir, name);
  await fs.writeFile(file, content);
  return { file, dir };
}
