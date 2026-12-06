// OOXML facts layer (v3): what MinerU flash drops from docx / pptx / xlsx.
//
// Measured on flash 4.0.7 (2026-09-26):
//   docx  tracked changes are silently ACCEPTED (deleted text vanishes, no
//         marker), comments are dropped, footnotes are not guaranteed;
//   pptx  speaker notes come back as `page_footnote` blocks (unlabelled);
//   xlsx  formula cells without a cached result are DROPPED (whole columns
//         vanish), multi-sheet workbooks collapse into one table, dates are
//         serial numbers.
//
// scripts/ooxml_facts.py (stdlib only, in the read sandbox) extracts the
// package facts; this module caches them per source sha256 and folds them
// into the flash pages before the shards are written, so read, search, cite
// and extract all see the same content:
//   docx  paragraphs with tracked changes are shown marked
//         (`<del author="…">old</del><ins author="…">new</ins>`); comments
//         become `comment` blocks next to their anchor; headers, footers,
//         footnotes and endnotes flash missed are appended, typed;
//   pptx  notes blocks are typed `speaker_notes`; hidden slides and slide
//         comments are stated;
//   xlsx  pages are built from the package itself: one page per sheet
//         (workbook order), cells as tables with the formula next to the
//         value, charts from their caches, cell notes. Formula cells with no
//         cached result are computed by LibreOffice at read time (when
//         installed) and said so.
// Matching facts to flash blocks is exact text equality / containment after
// whitespace normalisation — a fact, not a heuristic; whatever does not match
// is appended at the end of the page, never dropped.
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { CAS, jobPaths } from './paths.js';
import { baseBwrapArgs, envArgs } from './sandbox.js';
import { libreOffice } from './convert.js';
import { runChild, mkdirp, atomicWriteFile, newJobId, DocError, checkCancelled } from './util.js';
import { cleanupJob } from './runner.js';
import { extractBlockText } from './parse-index.js';

// bump when ooxml_facts.py OR the folding below changes: invalidates cached
// facts and the flash shards built from them (manifest.ooxml)
export const OOXML_FACTS_VERSION = 3;
export const OOXML_FORMATS = new Set(['docx', 'pptx', 'xlsx']);
export const CAS_OOXML = path.join(CAS, 'ooxml');
const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT_HOST = path.join(HERE, '..', 'scripts', 'ooxml_facts.py');
const FACTS_TIMEOUT_MS = () => Number(process.env.OPENCODE_DOCUMENT_OOXML_TIMEOUT_MS) || 120_000;
const XLSX_ROWS_PER_BLOCK = 100;

const factsFile = (sha256) => path.join(CAS_OOXML, `${sha256}-v${OOXML_FACTS_VERSION}.json`);

/** Manifest check shared by every reader of non-PDF flash caches. */
export function flashManifestCurrent(man, formatName) {
  if (man?.full !== true) return false;
  return !OOXML_FORMATS.has(formatName) || man.ooxml === OOXML_FACTS_VERSION;
}

async function runFactsJob(stagedPath, ext, { recalc = null, signal } = {}) {
  const jobId = newJobId('doc-ooxml');
  const p = jobPaths(jobId);
  try {
    await mkdirp(path.join(p.work, 'in'));
    await mkdirp(path.join(p.work, 'out'));
    await fs.copyFile(stagedPath, path.join(p.work, 'in', `input.${ext}`));
    await fs.copyFile(SCRIPT_HOST, path.join(p.work, 'ooxml_facts.py'));
    const facts = `/usr/bin/python3 /work/ooxml_facts.py /work/in/input.${ext} /work/out/facts.json`;
    let script = facts;
    if (recalc) {
      await mkdirp(path.join(p.work, 'lo-profile'));
      await mkdirp(path.join(p.work, 'recalc'));
      script = [
        `${recalc.path} --headless --norestore --nolockcheck --nodefault --nologo -env:UserInstallation=file:///work/lo-profile --convert-to xlsx --outdir /work/recalc /work/in/input.${ext} >/work/lo.log 2>&1`,
        `if test -s /work/recalc/input.xlsx; then ${facts} --values-from /work/recalc/input.xlsx; else ${facts}; echo NO-RECALC >&2; fi`,
      ].join('\n');
    }
    const r = await runChild('bwrap', [
      ...baseBwrapArgs(), '--bind', p.work, '/work',
      ...envArgs({ LANG: 'C.UTF-8', HOME: '/work', SAL_USE_VCLPLUGIN: 'svp', PATH: '/usr/bin:/bin', PYTHONDONTWRITEBYTECODE: '1' }),
      '--', 'bash', '-c', script,
    ], { timeoutMs: FACTS_TIMEOUT_MS(), signal });
    if (r.spawnError) throw new DocError('SANDBOX_UNAVAILABLE', r.spawnError);
    if (r.timedOut) throw new DocError('TIMEOUT', `OOXML facts pass exceeded ${FACTS_TIMEOUT_MS()} ms`);
    if (r.code !== 0) throw new DocError('PARSE_FAILED', `OOXML facts pass failed rc=${r.code}: ${String(r.stderr || '').trim().slice(-200)}`);
    const out = JSON.parse(await fs.readFile(path.join(p.work, 'out', 'facts.json'), 'utf8'));
    if (recalc && /NO-RECALC/.test(r.stderr ?? '')) out.recalc_failed = true;
    return out;
  } finally {
    await cleanupJob(jobId).catch(() => {});
  }
}

/**
 * Facts for one staged OOXML package, cached by content.
 * @param {object} a {stagedPath, sha256, ext}
 */
export async function ooxmlFacts({ stagedPath, sha256, ext, signal }) {
  checkCancelled(signal);
  const file = factsFile(sha256);
  try { return JSON.parse(await fs.readFile(file, 'utf8')); } catch { /* not cached */ }
  let facts = await runFactsJob(stagedPath, ext, { signal });
  if (facts.format === 'xlsx' && facts.formulas_uncached > 0) {
    const lo = await libreOffice({ signal });
    if (lo.available) {
      facts = await runFactsJob(stagedPath, ext, { recalc: lo, signal });
      facts.recalc_engine = facts.formulas_computed_at_read > 0 ? `LibreOffice ${lo.version}` : null;
    } else {
      facts.recalc_engine = null;
      facts.recalc_unavailable = 'LibreOffice not installed';
    }
  }
  await mkdirp(CAS_OOXML);
  checkCancelled(signal);
  await atomicWriteFile(file, JSON.stringify(facts));
  return facts;
}

// ---------------------------------------------------------------------------
// folding facts into flash pages
// ---------------------------------------------------------------------------

const norm = (s) => String(s ?? '').replace(/[  ]/g, ' ').replace(/\s+/g, ' ').trim();
const textBlock = (type, text, extra = {}) => ({ type, content: [{ type: 'text', content: text }], ...extra });
const who = (c) => [c.author, c.date ? String(c.date).slice(0, 10) : null].filter(Boolean).join(' · ');

// accepted-changes view of a marked block (comment anchors are accepted text)
const acceptedView = (t) => String(t ?? '').replace(/<del\b[^>]*>[\s\S]*?<\/del>/g, '').replace(/<\/?ins\b[^>]*>/g, '').replace(/<[^>]+>/g, ' ');

function renumber(page) {
  page.blocks = (page.blocks ?? []).map((b, i) => ({ ...b, index: i }));
  return page;
}

function commentText(c) {
  const tags = [`comment ${c.id}`, who(c), c.parent != null ? `reply to ${c.parent}` : null, c.resolved ? 'resolved' : null].filter(Boolean).join(' · ');
  const on = c.anchor ? ` on "${c.anchor.length > 160 ? `${c.anchor.slice(0, 160)}…` : c.anchor}"` : '';
  return `[${tags}]${on}: ${c.text}`;
}

// revisions inside table cells: the cell's HTML text equals the accepted
// paragraph text -> replace it with the marked text (valid inline HTML)
function markTable(b, paras, matched) {
  const body = (b.content ?? []).find((c) => c?.type === 'table_body' && typeof c.content === 'string');
  if (!body) return b;
  let html = body.content;
  let changed = false;
  for (const para of paras) {
    if (!para.in_table || matched.has(para) || !para.accepted) continue;
    const esc = para.accepted.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const at = html.indexOf(`>${esc}<`);
    if (at < 0) continue;
    html = `${html.slice(0, at + 1)}${para.marked}${html.slice(at + 1 + esc.length)}`;
    matched.add(para);
    changed = true;
  }
  if (!changed) return b;
  return { ...b, content: b.content.map((c) => (c === body ? { ...c, content: html } : c)), revised: true };
}

/** docx: marked revisions, comments, headers/footers/notes flash missed. */
export function foldDocx(pages, facts) {
  const out = pages.map((p) => ({ ...p, blocks: [...(p.blocks ?? [])] }));
  if (!out.length) out.push({ page_idx: 0, blocks: [] });
  // flash drops footnote reference marks; match without them
  const key = (t) => norm(String(t ?? '').replace(/\[\^e?\d+\]/g, ''));
  const byText = new Map();
  for (const para of facts.paragraphs ?? []) {
    const k = key(para.accepted);
    if (k && !byText.has(k)) byText.set(k, para);
  }
  const matched = new Set();
  const allText = [];
  for (const page of out) {
    page.blocks = page.blocks.map((b) => {
      const t = norm(extractBlockText(b));
      allText.push(t);
      if (b.type === 'table') return markTable(b, facts.paragraphs ?? [], matched);
      const para = t ? byText.get(key(t)) : null;
      if (!para || matched.has(para)) return b;
      matched.add(para);
      return { ...b, content: [{ type: 'text', content: para.marked }], revised: true };
    });
  }
  const last = out[out.length - 1];
  const tail = [];
  const unmatched = (facts.paragraphs ?? []).filter((p) => !matched.has(p) && norm(p.marked));
  if (unmatched.length) {
    tail.push(textBlock('revisions', [
      'Tracked changes not shown inline above (inside tables, lists or deleted paragraphs):',
      ...unmatched.map((p) => `- paragraph ${p.n}${p.in_table ? ' (table)' : ''}: ${p.marked}`),
    ].join('\n')));
  }
  const fmt = (facts.revisions ?? []).filter((r) => /format/.test(r.kind));
  if (fmt.length) {
    tail.push(textBlock('revisions', `Formatting revisions: ${fmt.length} (${[...new Set(fmt.map((r) => r.author).filter(Boolean))].join(', ') || 'unknown author'}) — not shown as text changes.`));
  }
  const present = (s) => { const k = norm(s); return k && allText.some((t) => t.includes(k)); };
  for (const h of facts.headers ?? []) if (!present(h)) tail.push(textBlock('header', h));
  for (const f of facts.footers ?? []) if (!present(f)) tail.push(textBlock('footer', f));
  for (const n of facts.footnotes ?? []) if (!present(n.text)) tail.push(textBlock('page_footnote', `[^${n.id}] ${n.text}`));
  for (const n of facts.endnotes ?? []) if (!present(n.text)) tail.push(textBlock('endnote', `[^e${n.id}] ${n.text}`));
  // comments go right after the first block containing their anchor text
  const comments = facts.comments ?? [];
  const after = new Map(); // block object -> comments
  for (const c of comments) {
    const k = norm(c.anchor);
    let host = null;
    if (k) {
      for (const page of out) {
        host = page.blocks.find((b) => key(acceptedView(extractBlockText(b))).includes(key(k))) ?? null;
        if (host) break;
      }
    }
    if (!host && c.parent != null) {
      const parentHost = [...after.entries()].find(([, cs]) => cs.some((x) => x.id === c.parent));
      if (parentHost) host = parentHost[0];
    }
    if (host) after.set(host, [...(after.get(host) ?? []), c]);
    else tail.push(textBlock('comment', commentText(c)));
  }
  for (const page of out) {
    page.blocks = page.blocks.flatMap((b) => [b, ...(after.get(b) ?? []).map((c) => textBlock('comment', commentText(c)))]);
  }
  last.blocks.push(...tail);
  out.forEach(renumber);
  const revisions = (facts.revisions ?? []).filter((r) => !/format|paragraph_mark/.test(r.kind)).length;
  return {
    pages: out,
    summary: {
      format: 'docx', revisions, formatting_revisions: fmt.length,
      revision_authors: [...new Set((facts.revisions ?? []).map((r) => r.author).filter(Boolean))],
      comments: comments.length, unresolved_comments: comments.filter((c) => !c.resolved).length,
      headers: (facts.headers ?? []).length, footers: (facts.footers ?? []).length,
      footnotes: (facts.footnotes ?? []).length, endnotes: (facts.endnotes ?? []).length,
      truncated: facts.truncated ?? {},
    },
  };
}

/** pptx: typed speaker notes, hidden slides, slide comments. */
export function foldPptx(pages, facts) {
  const out = pages.map((p) => ({ ...p, blocks: [...(p.blocks ?? [])] }));
  const slides = facts.slides ?? [];
  const warnings = [];
  if (slides.length && slides.length !== out.length) {
    warnings.push(`flash returned ${out.length} pages for ${slides.length} slides; notes/comments matched by position`);
  }
  let notes = 0; let comments = 0; const hidden = [];
  slides.forEach((s, i) => {
    const page = out[i];
    if (!page) return;
    const nk = norm(s.notes);
    if (nk) {
      notes += 1;
      let found = false;
      page.blocks = page.blocks.map((b) => {
        if (found || b.type === 'table') return b;
        const t = norm(extractBlockText(b));
        if (t && (t === nk || (b.type === 'page_footnote' && nk.includes(t)))) { found = true; return { ...b, type: 'speaker_notes' }; }
        return b;
      });
      if (!found) page.blocks.push(textBlock('speaker_notes', s.notes));
    }
    if (s.hidden) { hidden.push(s.n); page.blocks.unshift(textBlock('slide_status', 'Hidden slide (skipped in the slideshow).')); }
    for (const c of s.comments ?? []) {
      comments += 1;
      page.blocks.push(textBlock('comment', `[slide comment${c.reply ? ' reply' : ''}${who(c) ? ` · ${who(c)}` : ''}]: ${c.text}`));
    }
  });
  out.forEach(renumber);
  return { pages: out, summary: { format: 'pptx', slides: slides.length, notes, comments, hidden_slides: hidden }, warnings };
}

const escHtml = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const colNum = (letters) => [...letters].reduce((n, ch) => n * 26 + ch.charCodeAt(0) - 64, 0);
const colLetters = (n) => { let s = ''; while (n > 0) { const r = (n - 1) % 26; s = String.fromCharCode(65 + r) + s; n = Math.floor((n - 1) / 26); } return s; };
const splitRef = (ref) => { const m = /^([A-Z]{1,3})(\d+)$/.exec(ref ?? ''); return m ? [colNum(m[1]), Number(m[2])] : [0, 0]; };

/** Display text of one fact cell: value, then its formula. */
export function cellDisplay(c) {
  const [, value, kind, formula, computed] = c;
  if (!formula) return String(value ?? '');
  const v = value === '' || value == null ? '(no cached value)' : String(value);
  return `${v} [${formula}${computed ? '; computed at read' : ''}]${kind === 'error' ? '' : ''}`;
}

function sheetTables(rows) {
  let minC = Infinity; let maxC = 0;
  for (const [, cells] of rows) for (const c of cells) { const [cn] = splitRef(c[0]); if (cn) { minC = Math.min(minC, cn); maxC = Math.max(maxC, cn); } }
  if (!maxC) return [];
  const header = `<tr><th></th>${Array.from({ length: maxC - minC + 1 }, (_, i) => `<th>${colLetters(minC + i)}</th>`).join('')}</tr>`;
  const blocks = [];
  for (let i = 0; i < rows.length; i += XLSX_ROWS_PER_BLOCK) {
    const chunk = rows.slice(i, i + XLSX_ROWS_PER_BLOCK);
    const body = chunk.map(([r, cells]) => {
      const byCol = new Map(cells.map((c) => [splitRef(c[0])[0], c]));
      return `<tr><th>${escHtml(r)}</th>${Array.from({ length: maxC - minC + 1 }, (_, k) => {
        const c = byCol.get(minC + k);
        return `<td>${c ? escHtml(cellDisplay(c)) : ''}</td>`;
      }).join('')}</tr>`;
    }).join('');
    blocks.push({ type: 'table', content: [{ type: 'table_body', content: `<table>${header}${body}</table>` }], rows: `${chunk[0][0]}-${chunk[chunk.length - 1][0]}` });
  }
  return blocks;
}

// openpyxl/python charts carry no data caches: resolve the series from their
// cell references against the sheet facts
function cellMap(facts) {
  const m = new Map();
  for (const sh of facts.sheets ?? []) {
    const cells = new Map();
    for (const [, row] of sh.rows ?? []) for (const c of row) cells.set(c[0], c[1]);
    m.set(sh.name, cells);
  }
  return m;
}
function resolveRef(ref, cells, defaultSheet) {
  const m = /^(?:'((?:[^']|'')+)'|([^'!]+))?!?\$?([A-Z]{1,3})\$?(\d+)(?::\$?([A-Z]{1,3})\$?(\d+))?$/.exec(String(ref ?? '').trim());
  if (!m) return null;
  const sheet = m[1] ? m[1].replace(/''/g, "'") : (m[2] ?? defaultSheet);
  const map = cells.get(sheet);
  if (!map) return null;
  const [c1, r1] = [colNum(m[3]), Number(m[4])];
  const [c2, r2] = m[5] ? [colNum(m[5]), Number(m[6])] : [c1, r1];
  const out = [];
  for (let r = Math.min(r1, r2); r <= Math.max(r1, r2); r++) for (let c = Math.min(c1, c2); c <= Math.max(c1, c2); c++) out.push(map.get(`${colLetters(c)}${r}`) ?? '');
  return out;
}
function fillChart(ch, cells, sheetName) {
  for (const s of ch.series) {
    const refs = s.refs ?? [];
    const res = refs.map((r) => resolveRef(r, cells, sheetName));
    // c:tx/c:f is one cell (name); c:cat/c:f then c:val/c:f are ranges
    if (!s.name && res.length >= 1 && res[0]?.length === 1 && refs.length >= 2) s.name = String(res[0][0]);
    const ranges = res.filter((x, i) => x && !(i === 0 && x.length === 1 && refs.length >= 2));
    if (!s.values.length && ranges.length) s.values = ranges[ranges.length - 1].map(String);
    if (!s.categories?.length && ranges.length > 1) s.categories = ranges[0].map(String);
  }
  return ch;
}

function chartTable(ch) {
  const cats = ch.series.find((s) => s.categories?.length)?.categories ?? [];
  const n = Math.max(cats.length, ...ch.series.map((s) => s.values.length), 0);
  const head = `<tr><th></th>${ch.series.map((s) => `<th>${escHtml(s.name || '(series)')}</th>`).join('')}</tr>`;
  const body = Array.from({ length: n }, (_, i) => `<tr><td>${escHtml(cats[i] ?? i + 1)}</td>${ch.series.map((s) => `<td>${escHtml(s.values[i] ?? '')}</td>`).join('')}</tr>`).join('');
  return `<table>${head}${body}</table>`;
}

/** xlsx: pages built from the package — one page per sheet. */
export function xlsxPages(facts) {
  const pages = [];
  const cells = cellMap(facts);
  (facts.sheets ?? []).forEach((sh, i) => {
    const blocks = [];
    const state = sh.state && sh.state !== 'visible' ? ` · ${sh.state}` : '';
    blocks.push({ type: 'paragraph_title', level: 2, content: [{ type: 'text', content: `Sheet "${sh.name}"${sh.range ? ` (${sh.range})` : ''}${state}` }] });
    const info = [];
    if (sh.merged?.length) info.push(`merged cells: ${sh.merged.slice(0, 30).join(', ')}${sh.merged.length > 30 ? ` … (${sh.merged.length})` : ''}`);
    if (sh.uncached?.length) {
      const computed = facts.recalc_engine ? `values computed at read time by ${facts.recalc_engine}` : `no values (${facts.recalc_unavailable ?? 'recalculation failed'})`;
      info.push(`formula cells without a stored result: ${sh.uncached.slice(0, 20).join(', ')}${sh.uncached.length > 20 ? ` … (${sh.uncached.length})` : ''} — ${computed}`);
    }
    if (sh.truncated_rows) info.push(`${sh.truncated_rows} more rows not shown (read limit) — use document_analyze (pandas/openpyxl) for the full sheet`);
    if (sh.images) info.push(`${sh.images} picture(s) on this sheet (view:"image" renders them)`);
    if (info.length) blocks.push(textBlock('sheet_info', info.join('\n')));
    blocks.push(...sheetTables(sh.rows ?? []));
    if (!(sh.rows ?? []).length) blocks.push(textBlock('text', '(empty sheet)'));
    for (const ch0 of sh.charts ?? []) {
      const ch = fillChart(ch0, cells, sh.name);
      blocks.push({
        type: 'chart',
        content: [
          { type: 'chart_caption', content: `Chart${ch.title ? ` "${ch.title}"` : ''} (${ch.kinds.join(', ') || 'chart'})${ch.anchor ? ` at ${ch.anchor}` : ''}${ch.series.some((s) => s.refs?.length) ? ` — data ${ch.series.flatMap((s) => s.refs ?? []).slice(0, 3).join(', ')}` : ''}` },
          { type: 'chart_body', content: chartTable(ch) },
        ],
      });
    }
    for (const nt of sh.notes ?? []) {
      blocks.push(textBlock('comment', `[${nt.thread ? 'comment' : 'note'} ${nt.cell}${nt.author ? ` · ${nt.author}` : ''}${nt.reply ? ' · reply' : ''}]: ${nt.text}`));
    }
    pages.push(renumber({ page_idx: i, blocks }));
  });
  const extra = [];
  if (facts.external_links?.length) extra.push(`external workbook links: ${facts.external_links.slice(0, 10).join(', ')} (their values are the cached ones in this file)`);
  const names = (facts.defined_names ?? []).filter((d) => !d.hidden);
  if (names.length) extra.push(`defined names: ${names.slice(0, 40).map((d) => `${d.name}=${d.ref}`).join('; ')}`);
  if (facts.truncated?.cells) extra.push(`cell limit reached (${facts.truncated.cells} cells); later sheets may be incomplete — use document_analyze`);
  if (extra.length && pages.length) pages[0].blocks.splice(1, 0, textBlock('sheet_info', extra.join('\n')));
  pages.forEach(renumber);
  return {
    pages,
    summary: {
      format: 'xlsx', sheets: pages.length,
      hidden_sheets: (facts.sheets ?? []).filter((s) => s.state && s.state !== 'visible').map((s) => s.name),
      formulas: facts.formulas ?? 0, formulas_uncached: facts.formulas_uncached ?? 0,
      formulas_computed_at_read: facts.formulas_computed_at_read ?? 0, recalc_engine: facts.recalc_engine ?? null,
      charts: (facts.sheets ?? []).reduce((n, s) => n + (s.charts?.length ?? 0), 0),
      notes: (facts.sheets ?? []).reduce((n, s) => n + (s.notes?.length ?? 0), 0),
      external_links: (facts.external_links ?? []).length,
    },
  };
}

/** One sheet as CSV rows of displayed values (or formulas). */
export function sheetCsv(facts, name, { formulas = false } = {}) {
  const sh = (facts.sheets ?? []).find((s) => s.name === name);
  if (!sh) return null;
  let maxC = 0;
  for (const [, cells] of sh.rows ?? []) for (const c of cells) maxC = Math.max(maxC, splitRef(c[0])[0]);
  const esc = (v) => { const s = String(v ?? ''); return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const lines = [];
  let prev = 0;
  for (const [r, cells] of sh.rows ?? []) {
    const rn = Number(r);
    for (let k = prev + 1; k < rn; k++) lines.push('');
    prev = rn;
    const byCol = new Map(cells.map((c) => [splitRef(c[0])[0], c]));
    lines.push(Array.from({ length: maxC }, (_, i) => {
      const c = byCol.get(i + 1);
      if (!c) return '';
      return esc(formulas && c[3] ? c[3] : c[1]);
    }).join(','));
  }
  return { csv: `${lines.join('\n')}\n`, sheet: sh };
}

/** Human summary line for read/inspect headers (null when nothing to say). */
export function summaryLine(s) {
  if (!s) return null;
  if (s.format === 'docx') {
    const parts = [];
    if (s.revisions) parts.push(`${s.revisions} tracked change(s) by ${s.revision_authors.join(', ') || 'unknown'} — shown as <del>…</del><ins>…</ins>`);
    if (s.formatting_revisions) parts.push(`${s.formatting_revisions} formatting revision(s)`);
    if (s.comments) parts.push(`${s.comments} comment(s) (${s.unresolved_comments} unresolved) — shown as [comment …] blocks`);
    if (s.footnotes || s.endnotes) parts.push(`${s.footnotes} footnote(s), ${s.endnotes} endnote(s)`);
    return parts.length ? `review: ${parts.join(' · ')}` : null;
  }
  if (s.format === 'pptx') {
    const parts = [];
    if (s.notes) parts.push(`speaker notes on ${s.notes} slide(s) — [speaker notes] blocks`);
    if (s.hidden_slides?.length) parts.push(`hidden slides ${s.hidden_slides.join(', ')}`);
    if (s.comments) parts.push(`${s.comments} slide comment(s)`);
    return parts.length ? parts.join(' · ') : null;
  }
  if (s.format === 'xlsx') {
    const parts = [`${s.sheets} sheet(s) = pages`];
    if (s.hidden_sheets?.length) parts.push(`hidden: ${s.hidden_sheets.join(', ')}`);
    if (s.formulas) parts.push(`${s.formulas} formula(s) shown as value [=formula]`);
    if (s.formulas_uncached) parts.push(s.formulas_computed_at_read ? `${s.formulas_computed_at_read}/${s.formulas_uncached} uncached result(s) computed at read by ${s.recalc_engine}` : `${s.formulas_uncached} formula(s) have no stored result`);
    if (s.charts) parts.push(`${s.charts} chart(s)`);
    if (s.notes) parts.push(`${s.notes} cell note(s)`);
    if (s.external_links) parts.push(`${s.external_links} external link(s)`);
    return parts.join(' · ');
  }
  return null;
}
