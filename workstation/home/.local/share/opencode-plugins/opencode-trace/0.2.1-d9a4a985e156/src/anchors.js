// Anchors (acceptance protocol v1.2): the key moments of a reference, kept so they are never only in the context. An
// anchor names a part of a reference by a W3C Media Fragment (t= a span or an instant, xywh= a region, page=, line=), keeps a
// byte-exact excerpt of it in the evidence store under its own sha256 (a clip copied without re-encoding, a frame as PNG, an
// audio span as FLAC, a crop as PNG, the lines verbatim), and carries the note that says why it matters. Its key,
// `ref:<id>#<fragment>`, is a goal key like any other: a measuring tool reporting under it measures that moment.
// Recall: the frame recites the anchors every request, the anchors of what the agent just touched first; findings of a
// measurement that name a time span become anchors of their own, so a difference found is kept as the moment it was found in.
import { execFile } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

export const ANCHOR_LIMITS = Object.freeze({ perReference: 32, noteChars: 300, recite: 8, reciteBytes: 900, spanSeconds: 600, fromFindings: 6, timeoutMs: 120000 });
const one = (value, max) => String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, max);

/** `12.4`, `1:02.5`, `01:02:03.25` as seconds; undefined for anything else. */
export function seconds(text) {
  const parts = String(text ?? '').trim().split(':');
  if (!parts.length || parts.length > 3 || !parts.every(p => /^\d+(?:\.\d+)?$/.test(p))) return undefined;
  return parts.reduce((total, part) => total * 60 + Number(part), 0);
}
const number = n => String(Math.round(n * 1000) / 1000);

/** A fragment (`t=12.4-15`, `t=12.4,15`, `t=12.5`, `xywh=10,20,300,200`, `page=3`, `line=10-20`, joined by `&`), checked. */
export function parseFragment(input) {
  const text = String(input ?? '').trim().replace(/^#/, '');
  if (!text) throw new Error('ANCHOR_FRAGMENT_EMPTY: give at as t=<start>-<end>, t=<instant>, xywh=x,y,w,h, page=<n> or line=<a>-<b>');
  const out = {};
  for (const part of text.split('&')) {
    const [name, value = ''] = part.split('=');
    if (name === 't') {
      const [a, b] = value.split(/[-,]/);
      const start = seconds(a), end = b === undefined || b === '' ? undefined : seconds(b);
      if (start === undefined || (b !== undefined && b !== '' && end === undefined)) throw new Error(`ANCHOR_FRAGMENT_INVALID: t=${value} (seconds or [hh:]mm:ss, e.g. t=12.4-15 or t=1:02.5)`);
      if (end !== undefined && end <= start) throw new Error(`ANCHOR_FRAGMENT_INVALID: t=${value} ends before it starts`);
      if (end !== undefined && end - start > ANCHOR_LIMITS.spanSeconds) throw new Error(`ANCHOR_SPAN_TOO_LONG: ${number(end - start)} s; an anchor is at most ${ANCHOR_LIMITS.spanSeconds} s`);
      out.t = end === undefined ? [start] : [start, end];
    } else if (name === 'xywh') {
      const box = value.replace(/^pixel:/, '').split(',').map(Number);
      if (box.length !== 4 || !box.every(n => Number.isInteger(n) && n >= 0) || box[2] < 1 || box[3] < 1) throw new Error(`ANCHOR_FRAGMENT_INVALID: xywh=${value} (whole pixels x,y,w,h)`);
      out.xywh = box;
    } else if (name === 'page') {
      const page = Number(value);
      if (!Number.isInteger(page) || page < 1) throw new Error(`ANCHOR_FRAGMENT_INVALID: page=${value}`);
      out.page = page;
    } else if (name === 'line') {
      const [a, b = a] = value.split(/[-,]/).map(Number);
      if (!Number.isInteger(a) || !Number.isInteger(b) || a < 1 || b < a) throw new Error(`ANCHOR_FRAGMENT_INVALID: line=${value} (line=<first>-<last>, from 1)`);
      out.line = [a, b];
    } else throw new Error(`ANCHOR_FRAGMENT_INVALID: ${part} (t=, xywh=, page= or line=)`);
  }
  return out;
}

/** The canonical fragment: what the key carries, the same however the agent wrote it. */
export const fragmentId = f => [f.t ? `t=${f.t.map(number).join('-')}` : null, f.xywh ? `xywh=${f.xywh.join(',')}` : null,
  f.page ? `page=${f.page}` : null, f.line ? `line=${f.line.join('-')}` : null].filter(Boolean).join('&');
export const anchorKey = (handle, f) => `${handle}#${fragmentId(f)}`;
export const isAnchorKey = value => typeof value === 'string' && /^ref:[a-f0-9]{12,64}#[a-z]+=/.test(value);
export const referenceOfKey = key => String(key).split('#')[0];

/** What fits which reference: an audio anchor is a span, a picture has no time, a text has lines. */
export function checkFits(kind, mime, f) {
  const pdf = /pdf/.test(mime ?? '');
  if (kind === 'audio' && (!f.t || f.t.length !== 2 || f.xywh)) throw new Error('ANCHOR_DOES_NOT_FIT: an audio anchor is a span, t=<start>-<end>');
  if (kind === 'image' && (f.t || f.page || f.line)) throw new Error('ANCHOR_DOES_NOT_FIT: a picture has no time, page or lines: use xywh=x,y,w,h');
  if (kind === 'video' && !f.t) throw new Error('ANCHOR_DOES_NOT_FIT: a video anchor has a time, t=<start>-<end> or t=<instant>');
  if (kind === 'video' && f.xywh && f.t.length !== 1) throw new Error('ANCHOR_DOES_NOT_FIT: a region of a video is a region of one frame: t=<instant>&xywh=…');
  if (kind === 'text' && !f.line) throw new Error('ANCHOR_DOES_NOT_FIT: a text anchor names lines, line=<first>-<last>');
  if (f.page && !pdf) throw new Error('ANCHOR_DOES_NOT_FIT: page= is for a PDF');
}

const run = (file, args, timeout) => new Promise((resolve, reject) =>
  execFile(file, args, { encoding: 'buffer', maxBuffer: 512 * 1024 * 1024, timeout, killSignal: 'SIGKILL' }, (error, stdout, stderr) =>
    error ? reject(new Error(`ANCHOR_EXCERPT_FAILED: ${one(String(stderr || error.message), 300)}`)) : resolve(stdout)));

/**
 * The excerpt of `file` the fragment names, as bytes: lossless whatever the source. A video span is the original streams copied
 * (no re-encode; it starts at the keyframe at or before the start, which `exact: false` and the note say); a frame or a region
 * of one is that frame decoded to PNG; an audio span is its decoded samples as FLAC, to the sample; a region of a picture is
 * PNG; a PDF page is rendered at 150 dpi; lines are the text's own bytes.
 */
export async function excerptOf(file, { kind, mime }, f, { ffmpeg = '/usr/bin/ffmpeg', pdftoppm = '/usr/bin/pdftoppm', timeoutMs = ANCHOR_LIMITS.timeoutMs } = {}) {
  checkFits(kind, mime, f);
  const at = f.t ? number(f.t[0]) : undefined, to = f.t?.[1] !== undefined ? number(f.t[1]) : undefined;
  const crop = f.xywh ? [`-vf`, `crop=${f.xywh[2]}:${f.xywh[3]}:${f.xywh[0]}:${f.xywh[1]}`] : [];
  const quiet = ['-v', 'error', '-nostdin', '-threads', '2'];
  // Written to a file, not a pipe: FLAC and Matroska go back to fill in their headers (total samples, duration, cues), which a pipe cannot.
  const made = async (name, args, mime, exact, note) => {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'trace-anchor-'));
    try { await run(ffmpeg, [...quiet, ...args, '-y', path.join(dir, name)], timeoutMs); return { data: await fs.readFile(path.join(dir, name)), mime, exact, note }; }
    finally { await fs.rm(dir, { recursive: true, force: true }); }
  };
  if (kind === 'video' && to !== undefined)
    return made('clip.mkv', ['-ss', at, '-to', to, '-i', file, '-map', '0:v:0?', '-map', '0:a?', '-c', 'copy', '-avoid_negative_ts', 'make_zero'], 'video/x-matroska', false,
      'original streams copied, no re-encode; starts at the keyframe at or before the start');
  if (kind === 'video') return made('frame.png', ['-ss', at, '-i', file, '-frames:v', '1', ...crop, '-c:v', 'png'], 'image/png', true, 'that frame, decoded, as PNG');
  if (kind === 'audio') return made('span.flac', ['-ss', at, '-to', to, '-i', file, '-map', '0:a:0', '-c:a', 'flac'], 'audio/flac', true, 'the decoded samples of that span, as FLAC');
  if (kind === 'image') return made('region.png', ['-i', file, '-frames:v', '1', ...crop, '-c:v', 'png'], 'image/png', true, 'that region, as PNG');
  if (f.page) {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'trace-anchor-'));
    try {
      await run(pdftoppm, ['-f', String(f.page), '-l', String(f.page), '-r', '150', '-png', '-singlefile', file, path.join(dir, 'page')], timeoutMs);
      return { data: await fs.readFile(path.join(dir, 'page.png')), mime: 'image/png', exact: false, note: `page ${f.page} rendered at 150 dpi` };
    } finally { await fs.rm(dir, { recursive: true, force: true }); }
  }
  if (f.line) {
    const lines = (await fs.readFile(file, 'utf8')).split('\n');
    if (f.line[0] > lines.length) throw new Error(`ANCHOR_OUTSIDE: the text has ${lines.length} lines`);
    return { data: Buffer.from(lines.slice(f.line[0] - 1, f.line[1]).join('\n'), 'utf8'), mime: 'text/plain; charset=utf-8', exact: true, note: `lines ${f.line[0]}–${Math.min(f.line[1], lines.length)} verbatim` };
  }
  throw new Error('ANCHOR_DOES_NOT_FIT: nothing to excerpt');
}

/**
 * The time spans a finding's `where` names (`00:12.4–00:15.0`, `12.4–15.0 s`, `50–51 s, 51–52 s …`, `at 12.40 s`), as
 * fragments, at most `limit`. What names no time names no moment.
 */
export function spansIn(where, limit = 3) {
  const text = String(where ?? '');
  const time = String.raw`(\d+(?::\d+){0,2}(?:\.\d+)?)`;
  const found = [];
  for (const m of text.matchAll(new RegExp(`${time}\\s*s?\\s*[–—-]\\s*${time}\\s*s?\\b`, 'g'))) {
    const a = seconds(m[1]), b = seconds(m[2]);
    if (a !== undefined && b !== undefined && b > a && b - a <= ANCHOR_LIMITS.spanSeconds) found.push({ t: [a, b] });
    if (found.length >= limit) break;
  }
  if (!found.length) for (const m of text.matchAll(new RegExp(`${time}\\s*s\\b`, 'g'))) {
    const a = seconds(m[1]);
    if (a !== undefined) found.push({ t: [a] });
    if (found.length >= limit) break;
  }
  return found;
}

/** The bounded line recited every request: anchors of what was just touched first, then of open goals, then the newest. */
export function reciteAnchors(anchors, { touched = new Set(), openKeys = new Set(), limit = ANCHOR_LIMITS.recite, limitBytes = ANCHOR_LIMITS.reciteBytes } = {}) {
  const live = anchors.filter(a => !a.removed_at);
  if (!live.length) return null;
  const rank = a => (touched.has(referenceOfKey(a.key)) ? 4 : 0) + (openKeys.has(a.key) ? 2 : 0) + (a.source === 'finding' ? 0 : 1);
  const when = a => Date.parse(a.at ?? '') || 0;
  const ordered = [...live].sort((a, b) => rank(b) - rank(a) || when(b) - when(a));
  const cut = t => { const x = one(t, Infinity); return x.length <= 60 ? x : `${x.slice(0, 59)}…`; };
  const part = a => `${a.key}${a.media ? ` ${a.media}` : ''} "${cut(a.note)}"${touched.has(referenceOfKey(a.key)) ? ' [touched now]' : ''}${openKeys.has(a.key) ? ' [goal open]' : ''}`;
  let shown = Math.min(limit, ordered.length);
  const build = () => [...ordered.slice(0, shown).map(part), ...(ordered.length > shown ? [`+${ordered.length - shown} (trace_reference show)`] : [])].join(' · ');
  let line = build();
  while (Buffer.byteLength(line) > limitBytes && shown > 1) { shown--; line = build(); }
  return Buffer.byteLength(line) > limitBytes ? `${line.slice(0, limitBytes - 30)}… (trace_reference show)` : line;
}

export const anchorView = a => Object.fromEntries(Object.entries({ key: a.key, fragment: a.fragment, note: a.note, source: a.source, media: a.media,
  evidence: a.evidence_ref ? `evidence:${a.evidence_ref.slice(9, 21)}` : undefined, sha256: a.sha256, mime: a.mime, bytes: a.bytes, exact: a.exact,
  excerpt: a.excerpt_note, finding: a.finding, at: a.at, removed_at: a.removed_at })
  .filter(([, v]) => v !== undefined && v !== null));
