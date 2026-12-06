// E2E for hostroute.js in a real OpenCode (temp XDG, --standalone): built-in
// read on a PDF / notebook, a PDF attached with --file, on the LOCAL model
// (no document text leaves the machine). Usage:
//   node scripts/e2e-hostroute.mjs [pluginDir] [model]
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

const PLUGIN = process.argv[2] ?? path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const MODEL = process.argv[3] ?? 'local-qwen-auto/27b-dense';
const REAL = path.join(os.homedir(), '.config/opencode/opencode.jsonc');
const strip = (s) => s.replace(/("(?:\\.|[^"\\])*")|\/\/[^\n]*|\/\*[\s\S]*?\*\//g, (m, str) => str ?? '').replace(/,(\s*[}\]])/g, '$1');
const real = JSON.parse(strip(fs.readFileSync(REAL, 'utf8')));
const providers = structuredClone(real.providers ?? {});
const env = {};
let n = 0;
for (const p of Object.values(providers)) {
  if (p && typeof p.apiKey === 'string' && p.apiKey && !p.apiKey.startsWith('{env:')) { const k = `DOC_E2E_KEY_${n++}`; env[k] = p.apiKey; p.apiKey = `{env:${k}}`; }
}
const XDG = fs.mkdtempSync(path.join(os.tmpdir(), 'opencode-doc-e2e-'));
fs.chmodSync(XDG, 0o700);
fs.mkdirSync(path.join(XDG, 'opencode'), { recursive: true });
fs.writeFileSync(path.join(XDG, 'opencode', 'opencode.jsonc'), JSON.stringify({ plugins: [{ package: PLUGIN }], providers, model: real.model, ...(real.tokenizer ? { tokenizer: real.tokenizer } : {}) }, null, 2), { mode: 0o600 });
const FIX = path.join(path.dirname(new URL(import.meta.url).pathname), '..', 'tests', 'fixtures');
const cases = [
  { title: 'e2e-read-pdf', prompt: `Use ONLY the built-in read tool (not document_* tools) to read ${FIX}/book-30pp.pdf with offset 3 and limit 2. Report the first line of the tool output verbatim and the page numbers the output covers.` },
  { title: 'e2e-read-ipynb', prompt: `Use ONLY the built-in read tool to read ${FIX}/sample.ipynb. Report the first line of the tool output verbatim and how many cells it shows.` },
  { title: 'e2e-webfetch-pdf', prompt: 'Use the webfetch tool (format markdown) to fetch https://arxiv.org/pdf/1706.03762 . Report the first line of the tool output verbatim and the paper title.' },
  { title: 'e2e-read-text', prompt: `Use ONLY the built-in read tool to read ${path.join(path.dirname(new URL(import.meta.url).pathname), '..', 'package.json')} and then list the directory ${FIX} with the read tool. Report the "name" field and how many entries the directory has.` },
  { title: 'e2e-attach-docx', file: `${FIX}/ooxml/rich.docx`, prompt: 'Do not call any tool. From the attached Word document as you received it: quote its first bracketed header line exactly, then list every tracked change (who deleted/inserted what) and every comment with its author.' },
  { title: 'e2e-attach-pdf', file: `${FIX}/electronic-3pp.pdf`, prompt: 'Do not call any tool. Quote the first line of the attached PDF content exactly as you received it (including any bracketed header), then summarize the document in one sentence.' },
];
const only = (process.env.ONLY ?? '').split(',').filter(Boolean);
let failed = 0;
try {
  for (const c of cases.filter((x) => !only.length || only.includes(x.title))) {
    const args = ['run', '--standalone', '--auto', '--format', 'json', '--title', c.title, '--model', MODEL];
    if (c.file) args.push('--file', c.file);
    const r = spawnSync(process.env.OPENCODE_BIN ?? 'opencode', [...args, c.prompt], { env: { ...process.env, XDG_CONFIG_HOME: XDG, ...env }, encoding: 'utf8', timeout: 400000, maxBuffer: 64 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'] });
    const tools = []; let text = '';
    for (const line of (r.stdout ?? '').split('\n')) {
      let ev; try { ev = JSON.parse(line); } catch { continue; }
      const p = ev.part ?? ev.properties?.part ?? {};
      if (p.type === 'tool') tools.push(`${p.tool}: ${String(p.state?.output ?? p.state?.error ?? '').split('\n')[0].slice(0, 200)}`);
      if (p.type === 'text' && p.text) text = p.text;
    }
    console.log(`\n=== ${c.title} (exit ${r.status}${r.error ? ` ${r.error.code}` : ''})`);
    for (const t of tools) console.log(`  tool ${t}`);
    console.log(`  answer: ${text.slice(0, 600).replace(/\n/g, ' ⏎ ')}`);
    if (r.status !== 0) { failed++; console.log(String(r.stderr).slice(-800)); }
  }
} finally {
  fs.rmSync(XDG, { recursive: true, force: true });
}
process.exit(failed ? 1 : 0);
