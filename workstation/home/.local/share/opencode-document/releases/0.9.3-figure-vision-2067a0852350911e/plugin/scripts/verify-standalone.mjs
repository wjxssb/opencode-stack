// R4/P3 standalone regression driver (new XDG rules):
//   - temp XDG via mkdtempSync + chmod 0700, removed in finally (trap)
//   - MINIMAL config: plugins entry -> the NEW release; providers + model
//     copied from the real config, but every apiKey replaced by an
//     {env:DOC_VERIFY_KEY_n} reference — the values are injected into the
//     spawned opencode process env only, never written to disk, never printed
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';

const REAL = path.join(os.homedir(), '.config/opencode/opencode.jsonc');
const NEW_RELEASE = process.argv[2] ?? '/home/frank/.local/share/opencode-document/releases/0.1.0-1252d2f/plugin';

function stripComments(s) {
  let out = '', i = 0, str = false;
  while (i < s.length) {
    const c = s[i];
    if (str) { out += c; if (c === '\\') { out += s[i + 1] ?? ''; i += 2; continue; } if (c === '"') str = false; i++; continue; }
    if (c === '"') { str = true; out += c; i++; continue; }
    if (c === '/' && s[i + 1] === '/') { while (i < s.length && s[i] !== '\n') i++; continue; }
    if (c === '/' && s[i + 1] === '*') { i += 2; while (i < s.length && !(s[i] === '*' && s[i + 1] === '/')) i++; i += 2; continue; }
    out += c; i++;
  }
  return out;
}
const real = JSON.parse(stripComments(fs.readFileSync(REAL, 'utf8')).replace(/,(\s*[}\]])/g, '$1'));

// minimal config: plugins -> NEW release; providers with {env:} key references
const providers = structuredClone(real.providers ?? {});
const env = {};
let n = 0;
for (const p of Object.values(providers)) {
  if (p && typeof p.apiKey === 'string' && p.apiKey && !p.apiKey.startsWith('{env:')) {
    const name = `DOC_VERIFY_KEY_${n++}`;
    env[name] = p.apiKey;
    p.apiKey = `{env:${name}}`;
  }
}
// v2: the tokenizer families travel with the config (read cap counts with them)
const minimal = { plugins: [{ package: NEW_RELEASE }], providers, model: real.model, ...(real.tokenizer ? { tokenizer: real.tokenizer } : {}) };

const XDG = fs.mkdtempSync(path.join(os.tmpdir(), 'opencode-doc-verify-'));
fs.chmodSync(XDG, 0o700);
fs.mkdirSync(path.join(XDG, 'opencode'), { recursive: true });
const cfgPath = path.join(XDG, 'opencode', 'opencode.jsonc');
fs.writeFileSync(cfgPath, JSON.stringify(minimal, null, 2));
fs.chmodSync(cfgPath, 0o600);

const childEnv = { ...process.env, XDG_CONFIG_HOME: XDG, ...env };
const OUT = '/home/frank/src/opencode-document/out';
fs.mkdirSync(OUT, { recursive: true });

const cases = [
  { title: 'r4b-verify-1', file: 'run1.json', timeout: 280000, prompt: '依次完成并如实报告：1) document_inspect 检查 /home/frank/src/opencode-document/tests/fixtures/electronic-3pp.pdf；2) document_read 读取 /home/frank/下载/WEEK1/Liquid_Penetrant_PT_Review_19_Questions_CN.pdf 第 1-2 页（默认 tier）；3) document_read 以 tier:"basic" 读取 /home/frank/src/opencode-document/out/qa-samples/qa-formulas.pdf；4) document_inspect 检查 /home/frank/src/opencode-document/out/qa-samples/qa-book.xlsx。' },
  { title: 'r4b-verify-2', file: 'run2.json', timeout: 280000, prompt: '依次完成并如实报告：1) 尝试 document_read 读取 /home/frank/.ssh/id_rsa，报告返回的错误码；2) document_read 读取 /home/frank/src/opencode-document/out/qa-samples/qa-long-80p.pdf 第 1 页且 limit:"500"，报告 truncated 与 next；3) 用该 next 作为 cursor（limit 同为 500）再读一次，确认能继续。' },
  { title: 'r4b-verify-3', file: 'run3.json', timeout: 280000, prompt: '只调用以下两个 document 工具并报告工具输出，不要读取任何源码或其他文件：1) document_read 读取 /home/frank/src/opencode-document/out/gate-samples/qa-slides-16x9.pdf（默认 tier），报告 fallback 是否触发、basic 是否被调用；2) document_read 读取 /home/frank/src/opencode-document/out/gate-samples/qa-watermark-scan.pdf（默认 tier），报告 metadata 里 fallback.reasons 的每页判定（needs_ocr / image_dominant）与 merge 字段，以及合并后正文是否含「磁粉检测」。' },
  { title: 'r4b-verify-4', file: 'run4.json', timeout: 280000, prompt: '只使用 document_author 和 document_inspect，按 document-author-docx 技能流程完成并报告每步的 sha256 与 inspect 结果：1) 用 document_author（lang:"python"）新建 /home/frank/src/opencode-document/out/standalone-author/sa.docx（一个一级标题"独立验证 Standalone"+一个要点段落），目标目录已存在；2) 用 document_author 编辑这个已有文件（inputs 带上它，overwrite:true，追加二级标题"编辑 Edit"）；3) 两次都报告 document_author 返回的 collected sha256 与 inspections 结果。' },
  // R-opt (parity) cases — run on the LOCAL image-capable model so no document
  // text leaves the machine and the view=auto image path is exercised
  { title: 'r5-verify-5', file: 'run5.json', timeout: 400000, model: 'local-qwen-auto/27b-dense', prompt: '只调用 document_search 和 document_cite，不要读源码：1) document_search 在 /home/frank/下载/WEEK2 中搜索「退磁」，报告前 3 条结果的文件名、页码、locator 以及 index_status；2) 从第 1 条结果的片段里摘一句原文，用 document_cite（带该结果的 locator）校验，报告 verified 与 match_scope；3) 再用 document_cite 校验一句你编造的、文中不存在的话，报告 verified。' },
  { title: 'r5-verify-6', file: 'run6.json', timeout: 400000, model: 'local-qwen-auto/27b-dense', prompt: '只调用 document_read 和 document_analyze，不要读源码：1) document_read 读取 /home/frank/src/opencode-document/out/qa-samples/qa-tables.pdf（默认参数），报告 images_attached（页码与原因）并用一句话描述你在附带的页面图片里看到的表格；2) document_analyze，inputs 为 ["/home/frank/src/opencode-document/out/standalone-author/scores.csv"]，用 pandas 按 method 分组求 score 平均值并打印，再画柱状图保存到 /out/chart.png，报告打印结果与返回的图片数量。' },
  { title: 'r5-verify-7', file: 'run7.json', timeout: 400000, model: 'local-qwen-auto/27b-dense', prompt: '只调用 document_read 和 document_author，不要读源码：1) document_read 以 view:"image"、range:"1-2" 读取 /home/frank/src/opencode-document/out/qa-samples/qa-deck.pptx，报告附带了几张幻灯片图片，并用一句话描述第 1 张图片的内容；2) document_author（lang:"python"，overwrite:true）用 openpyxl 新建 /home/frank/src/opencode-document/out/standalone-author/f.xlsx：A1=10，A2=0，A3 写公式 =A1/A2，A4 写公式 =A1*2；报告返回结果里 formula_check 的公式数、错误单元格与计算值。' },
  // v2 (page store + Claude Code parity) on the 5166-page book, local model
  { title: 'v2-verify-8', file: 'run8.json', timeout: 600000, model: 'local-qwen-auto/27b-dense', prompt: '只调用 document_* 工具，不要读源码，逐步如实报告工具输出：1) document_inspect /home/frank/下载/诡秘之主.pdf，报告页数、书签数、text layer 与 layout 覆盖；2) document_read 同一文件 query:"第十章 常态"，报告 section 页码与前两句正文；3) document_search 同一文件搜索「罗塞尔大帝的日记」，报告前 2 条的页码与 locator；4) document_read 同一文件 range:"1001-1300"，报告 window、tokens、token_budget 与 spill 路径；5) 用完全相同的参数再调用一次第 4 步，报告返回是否为 unchanged。' },
];

// ONLY=<title>[,<title>] runs a subset (diagnosis); the release gate runs all
const only = (process.env.ONLY ?? '').split(',').filter(Boolean);
let failed = 0;
for (const c of cases.filter((x) => !only.length || only.includes(x.title))) {
  const args = ['run', '--standalone', '--auto', '--format', 'json', '--title', c.title];
  if (c.model) args.push('--model', c.model);
  const r = spawnSync('opencode', [...args, c.prompt],
    { env: childEnv, encoding: 'utf8', timeout: c.timeout, maxBuffer: 64 * 1024 * 1024 });
  fs.writeFileSync(path.join(OUT, c.file), r.stdout ?? '');
  const briefs = [];
  for (const line of (r.stdout ?? '').split('\n')) {
    let ev; try { ev = JSON.parse(line); } catch { continue; }
    const p = ev.part ?? {};
    if (p.type === 'tool' && p.tool?.startsWith('document_')) {
      const out = typeof p.state?.output === 'string' ? p.state.output : '';
      const m = /```json\n([\s\S]*?)\n```$/.exec(out);
      if (m) { try { const j = JSON.parse(m[1]); briefs.push({ tool: j.tool ?? p.tool, ok: j.ok, code: j.code ?? undefined, tier: j.tier ?? undefined, truncated: j.truncated ?? undefined, sheets: j.office?.sheets?.length ?? undefined, images: Array.isArray(j.images_attached) ? j.images_attached.length : (Array.isArray(j.images) ? j.images.length : undefined), results: j.results?.length ?? undefined, index: j.index_status ?? undefined, verified: j.verified ?? undefined, scope: j.match_scope ?? undefined }); } catch { briefs.push({ tool: p.tool, parse: 'fail' }); } }
    }
  }
  console.log(`${c.title}: rc=${r.status} tools=${JSON.stringify(briefs)}`);
  if (r.status !== 0 || briefs.some((b) => b.parse === 'fail')) failed++;
}

// cleanup (trap equivalent)
fs.rmSync(XDG, { recursive: true, force: true });
console.log('xdg removed:', !fs.existsSync(XDG), '| failed_runs:', failed);
process.exit(failed ? 1 : 0);
