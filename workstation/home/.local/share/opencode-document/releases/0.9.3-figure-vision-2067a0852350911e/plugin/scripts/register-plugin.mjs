#!/usr/bin/env node
// Surgical editor for the "plugins" array in opencode.jsonc.
//
// Contract (hard user rule): ONLY the plugins array is ever touched; the
// operation is idempotent; the write is atomic (tmp file + rename); output
// is limited to entry counts and byte deltas — file content is NEVER
// printed. Bytes outside the array (comments, provider blocks, tokenizer
// families, model limits, ...) are preserved byte-for-byte.
//
// Usage:
//   register-plugin.mjs --check                 [packagePath] [--config <file>]
//   register-plugin.mjs --add                   [packagePath] [--config <file>]
//   register-plugin.mjs --remove                [packagePath] [--config <file>]
//   register-plugin.mjs --dry-run --add         [packagePath] [--config <file>]
//   register-plugin.mjs --dry-run --remove      [packagePath] [--config <file>]
//
// Exit codes: 0 = ok (including idempotent no-op), 1 = error, 2 = usage.

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const DEFAULT_CONFIG = path.join(os.homedir(), '.config', 'opencode', 'opencode.jsonc');
const DEFAULT_PKG = path.join(os.homedir(), '.local/share/opencode-document/current/plugin');

function usage() {
  console.error('usage: register-plugin.mjs --check|--add|--remove [--dry-run] [--config <file>] [packagePath]');
  process.exit(2);
}

const args = { config: DEFAULT_CONFIG, pkg: DEFAULT_PKG, op: null, dryRun: false };
for (let i = 2; i < process.argv.length; i++) {
  const a = process.argv[i];
  if (a === '--add') args.op = args.op ?? 'add';
  else if (a === '--remove') args.op = args.op ?? 'remove';
  else if (a === '--check') { args.op = 'check'; args.dryRun = true; }
  else if (a === '--dry-run') args.dryRun = true;
  else if (a === '--config') args.config = process.argv[++i];
  else if (a.startsWith('-')) usage();
  else args.pkg = a;
}
if (!args.op) usage();

const raw = fs.readFileSync(args.config, 'utf8');

// ---- state-machine scan: strings, line comments, block comments ------------
// Walks the raw text tracking lexical state and, at object depth 1, locates
// the "plugins" key and its array; returns exact offsets so edits are
// byte-exact. Comments/strings anywhere (including inside the array) are
// handled; strings may contain //, ], commas, braces.
function scanPluginsArray(text) {
  let depthObj = 0; // {} nesting
  let i = 0;
  let keyIdx = -1;
  let open = -1;
  const stack = []; // bracket kinds for array depth inside the array
  let inStr = false;
  let inLine = false;
  let inBlock = false;
  let state = 'root'; // root -> afterKey -> inArray
  let arrayDepth = 0;
  const commas = []; // offsets of depth-0 commas inside the array
  let close = -1;
  let elemStart = -1;

  const isKeyStart = (pos) => {
    if (text.slice(pos, pos + 9) !== '"plugins"') return false;
    let j = pos + 9;
    while (j < text.length && /\s/.test(text[j])) j++;
    return text[j] === ':';
  };

  while (i < text.length) {
    const c = text[i];
    const c2 = text.slice(i, i + 2);
    if (inStr) {
      if (c === '\\') { i += 2; continue; }
      if (c === '"') inStr = false;
      i++; continue;
    }
    if (inLine) { if (c === '\n') inLine = false; i++; continue; }
    if (inBlock) { if (c2 === '*/') { inBlock = false; i += 2; continue; } i++; continue; }
    if (c === '"') {
      inStr = true;
      if (state === 'root' && depthObj === 1 && isKeyStart(i)) {
        keyIdx = i;
        state = 'afterKey';
      }
      i++; continue;
    }
    if (c2 === '//') { inLine = true; i += 2; continue; }
    if (c2 === '/*') { inBlock = true; i += 2; continue; }
    if (c === '{' || c === '[') {
      if (state === 'afterKey' && c === '[') { open = i; state = 'inArray'; arrayDepth = 1; elemStart = i + 1; i++; continue; }
      if (state === 'root') depthObj += c === '{' ? 1 : 0;
      i++; continue;
    }
    if (c === '}') { if (state === 'root') depthObj -= 1; i++; continue; }
    if (state === 'inArray') {
      if (c === '[') { arrayDepth++; i++; continue; }
      if (c === ']') {
        arrayDepth--;
        if (arrayDepth === 0) { close = i; break; }
        i++; continue;
      }
      if (c === ',' && arrayDepth === 1) { commas.push(i); i++; continue; }
      i++; continue;
    }
    i++;
  }
  if (keyIdx === -1 || open === -1 || close === -1) return null;
  return { keyIdx, open, close, commas };
}

// ---- JSONC-aware parse (comments + trailing commas) for validation ----------
function parseJsonc(text) {
  let out = '', i = 0, str = false;
  while (i < text.length) {
    const c = text[i];
    if (str) {
      out += c;
      if (c === '\\') { out += text[i + 1] ?? ''; i += 2; continue; }
      if (c === '"') str = false;
      i++; continue;
    }
    if (c === '"') { str = true; out += c; i++; continue; }
    if (c === '/' && text[i + 1] === '/') { while (i < text.length && text[i] !== '\n') i++; continue; }
    if (c === '/' && text[i + 1] === '*') { i += 2; while (i < text.length && !(text[i] === '*' && text[i + 1] === '/')) i++; i += 2; continue; }
    out += c; i++;
  }
  return JSON.parse(out.replace(/,(\s*[}\]])/g, '$1'));
}

const scan = scanPluginsArray(raw);
if (!scan) { console.error('FATAL: top-level "plugins" array not found'); process.exit(1); }
const { open, close, commas } = scan;
const region = raw.slice(open, close + 1);

function entryCount() {
  const cfg = parseJsonc(raw);
  if (!Array.isArray(cfg.plugins)) return -1;
  return cfg.plugins.length;
}
function hasEntry() {
  const cfg = parseJsonc(raw);
  return Array.isArray(cfg.plugins) && cfg.plugins.some((x) => x && typeof x === 'object' && x.package === args.pkg);
}
function bytesOf(text) { return Buffer.byteLength(text, 'utf8'); }

// ---- plan builders (pure: raw -> newRaw) ------------------------------------
function planAdd() {
  if (region.includes(args.pkg)) return { newRaw: raw, delta: 0, noop: 'entry already present' };
  const inner = raw.slice(open + 1, close);
  const leadingWs = inner.match(/^\s*/)[0];
  const trailingWs = inner.match(/\s*$/)[0];
  const body = inner.slice(leadingWs.length, inner.length - trailingWs.length);
  const bodyTrim = body.trim();
  if (!bodyTrim) {
    // empty (or whitespace-only) array: insert the first entry, no comma
    const entryOnly = '{"package": "' + args.pkg + '"}';
    const newRaw = raw.slice(0, open + 1) + leadingWs + entryOnly + trailingWs + raw.slice(close);
    return { newRaw, delta: bytesOf(newRaw) - bytesOf(raw), noop: null };
  }
  // indent of the LAST line of the array body (the line a new entry joins)
  const lines = body.split('\n');
  const ind = lines.length > 1 ? lines[lines.length - 1].match(/^[ \t]*/)[0] : '';
  // if the array already ends with a dangling comma, do not add another one
  const sep = bodyTrim.endsWith(',') ? '\n' : ',\n';
  const entry = '{"package": "' + args.pkg + '"}';
  const newInner = leadingWs + bodyTrim + sep + ind + entry + trailingWs;
  const newRaw = raw.slice(0, open + 1) + newInner + raw.slice(close);
  return { newRaw, delta: bytesOf(newRaw) - bytesOf(raw), noop: null };
}

function planRemove() {
  if (!region.includes(args.pkg)) return { newRaw: raw, delta: 0, noop: 'entry not present' };
  // top-level segments of the array (split on depth-0 commas); an entry is
  // removed by cutting [preceding comma, element content end) so that any
  // whitespace between the element and the next comma / closing bracket is
  // preserved and exactly one comma goes away with the element
  const cuts = [open + 1, ...commas, close];
  const segs = [];
  for (let k = 0; k < cuts.length - 1; k++) segs.push({ start: cuts[k], end: cuts[k + 1] });
  const idx = segs.findIndex((s) => raw.slice(s.start, s.end).includes(args.pkg));
  if (idx === -1) { console.error('FATAL: entry found by parse but not in raw array region'); process.exit(1); }
  const segText = raw.slice(segs[idx].start, segs[idx].end);
  const contentStart = segs[idx].start + (segText.length - segText.replace(/^\s+/, '').length);
  const contentEnd = segs[idx].start + segText.replace(/\s+$/, '').length;
  if (idx > 0) {
    const cut = raw.slice(commas[idx - 1], contentEnd);
    return { newRaw: raw.slice(0, commas[idx - 1]) + raw.slice(contentEnd), delta: -bytesOf(cut), noop: null };
  }
  // first (or only) element: cut content + the following comma if present
  const nextCut = commas.length ? commas[0] + 1 : close;
  const cut = raw.slice(contentStart, nextCut);
  return { newRaw: raw.slice(0, contentStart) + raw.slice(nextCut), delta: -bytesOf(cut), noop: null };
}

// ---- execute ----------------------------------------------------------------
const count = entryCount();
if (count < 0) { console.error('FATAL: plugins is not an array'); process.exit(1); }

if (args.op === 'check') {
  console.log(`plugins: ${count} entries; target ${hasEntry() ? 'present' : 'absent'} (no write)`);
  process.exit(0);
}

const plan = args.op === 'add' ? planAdd() : planRemove();
const verb = args.op === 'add' ? 'add' : 'remove';
if (plan.noop) {
  console.log(`plugins: ${count} entries; ${verb}: ${plan.noop}; 0 bytes changed (idempotent no-op)`);
  process.exit(0);
}
const newCfg = parseJsonc(plan.newRaw);
const newCount = Array.isArray(newCfg.plugins) ? newCfg.plugins.length : -1;
if (newCount !== count + (args.op === 'add' ? 1 : -1)) {
  console.error(`FATAL: entry count would go ${count} -> ${newCount}; refusing`);
  process.exit(1);
}
// invariant: everything outside the array region is byte-identical
const before = raw.slice(0, open + 1);
const after = raw.slice(close);
if (!plan.newRaw.startsWith(before) || !plan.newRaw.endsWith(after)) {
  console.error('FATAL: edit would touch bytes outside the plugins array; refusing');
  process.exit(1);
}
if (args.dryRun) {
  console.log(`plugins: ${count} entries; dry-run ${verb}: ${newCount} entries after; byte delta ${plan.delta >= 0 ? '+' : ''}${plan.delta} (no write)`);
  process.exit(0);
}
const tmp = args.config + '.tmp-register-' + process.pid;
fs.writeFileSync(tmp, plan.newRaw, 'utf8');
fs.renameSync(tmp, args.config);
console.log(`plugins: ${count} -> ${newCount} entries; byte delta ${plan.delta >= 0 ? '+' : ''}${plan.delta}; write atomic (tmp+rename); array-only edit`);
