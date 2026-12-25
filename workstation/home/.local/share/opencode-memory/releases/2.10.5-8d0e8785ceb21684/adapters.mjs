// UEG element adapters: a file's exact bytes → its elements, each with a byte range in those bytes. Deterministic: the same
// bytes give the same elements. A new kind of file needs one adapter here; identity, pins, relations and incremental update
// do not change. What an adapter could not do is said (coverage), never hidden:
//   parsed       every part was read
//   partial      the parser met errors; what it read is kept
//   outline      a data file read to its top levels of keys (two); deeper keys are elements when asked for, not before
//   file-only    no adapter for this kind: the file itself is the element (identity, hash, type)
//   unsupported  the parser does not know the language
//   unavailable  the parser could not be started on this machine
//   failed       the parser failed on these bytes
//
// Code, JSON, YAML and TOML go to adapters/ueg_parse.py (tree-sitter, the language pack the code-intelligence service already
// ships; no second parser is installed). Markdown and plain text are read here.

import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const HERE = path.dirname(new URL(import.meta.url).pathname)
const LANG = {
  ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
  ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx", ".go": "go", ".rs": "rust", ".c": "c", ".h": "c",
  ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".java": "java", ".kt": "kotlin", ".rb": "ruby",
  ".php": "php", ".swift": "swift", ".cs": "csharp", ".lua": "lua", ".sh": "bash", ".bash": "bash", ".zsh": "bash",
  ".json": "json", ".jsonc": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".css": "css", ".html": "html", ".sql": "sql",
}
const TEXT = new Set([".md", ".markdown", ".mdx", ".txt", ".rst", ".log"])
// documents and media (adapters/ueg_docs.py): elements located by page, part, slide, sheet, region or time, not by bytes
const DOCS = {
  ".pdf": "pdf", ".docx": "docx", ".docm": "docx", ".pptx": "pptx", ".pptm": "pptx", ".xlsx": "xlsx", ".xlsm": "xlsx", ".zip": "zip", ".jar": "zip",
  ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image", ".bmp": "image", ".tif": "image", ".tiff": "image",
  ".mp4": "media", ".mkv": "media", ".webm": "media", ".mov": "media", ".avi": "media", ".mp3": "media", ".wav": "media", ".flac": "media",
  ".ogg": "media", ".m4a": "media", ".aac": "media", ".opus": "media",
}
/** The adapter's name for one file's bytes: the key a revision's parse is kept under (the same bytes read by another adapter
 *  are another parse). */
export function adapterName(file, bytes, { maxBytes = 4 << 20 } = {}) {
  const a = adapterFor(file, bytes)
  if (a.kind === "doc") return `doc:${a.doc}`
  const binary = bytes.subarray(0, 8192).includes(0)
  // binary bytes under a source or text name: what they are decides (a Word file saved as notes.txt is a Word file)
  const sniffed = binary ? sniffDoc(bytes) : null
  if (sniffed) return `doc:${sniffed}`
  if (bytes.length > maxBytes) return "file:large"
  if (binary) return "file:binary"
  if (a.kind === "code") return `tree-sitter:${a.lang}`
  return a.kind === "markdown" ? "markdown" : a.kind === "text" ? "text" : "file"
}

/** Adapters whose elements are byte ranges of the file: the only ones a precise edit may write through. */
export const BYTE_ADAPTERS = (adapter) => /^tree-sitter:/.test(adapter) || adapter === "markdown" || adapter === "text"

/** What a document's bytes are, whatever the file is called: an Office package by its parts, a PDF or image by its magic. */
export function sniffDoc(bytes) {
  if (!bytes || bytes.length < 4) return null
  const b = Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  if (b.subarray(0, 1024).includes("%PDF-")) return "pdf"
  if (b[0] === 0x50 && b[1] === 0x4b && b[2] === 0x03 && b[3] === 0x04) {
    // a zip: the part names are stored uncompressed in its headers
    if (b.includes("word/document.xml")) return "docx"
    if (b.includes("ppt/presentation.xml")) return "pptx"
    if (b.includes("xl/workbook.xml")) return "xlsx"
    return "zip"
  }
  if (b[0] === 0x89 && b.subarray(1, 4).toString() === "PNG") return "image"
  if (b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return "image"
  if (b.subarray(0, 4).toString() === "GIF8" || (b.subarray(0, 4).toString() === "RIFF" && b.subarray(8, 12).toString() === "WEBP")) return "image"
  if ((b[0] === 0x49 && b[1] === 0x49 && b[2] === 0x2a) || (b[0] === 0x4d && b[1] === 0x4d && b[3] === 0x2a)) return "image"
  return null
}

/** Which adapter reads a file: a document by what its bytes are (a .docx that is a workbook is read as a workbook), then by
 *  its name (and, with no extension, a shebang). */
export function adapterFor(file, head = null) {
  const ext = path.extname(file).toLowerCase()
  if (DOCS[ext] || (head && !LANG[ext] && !TEXT.has(ext))) {
    const sniffed = head ? sniffDoc(head) : null
    // media are told by name (their containers are many); the rest by content when it says, else by name
    if (DOCS[ext] === "media") return { kind: "doc", doc: "media" }
    if (sniffed) return { kind: "doc", doc: sniffed }
    if (DOCS[ext]) return { kind: "doc", doc: DOCS[ext] }
  }
  if (LANG[ext]) return { kind: "code", lang: LANG[ext] }
  if ([".md", ".markdown", ".mdx"].includes(ext)) return { kind: "markdown" }
  if (TEXT.has(ext)) return { kind: "text" }
  if (!ext && head) {
    const m = head.subarray(0, 120).toString("utf8").match(/^#!.*\b(python3?|node|bun|bash|sh|zsh)\b/)
    if (m) return { kind: "code", lang: { python: "python", python3: "python", node: "javascript", bun: "javascript", bash: "bash", sh: "bash", zsh: "bash" }[m[1]] }
  }
  return { kind: "file" }
}

/** What the tree-sitter parser needs: the interpreter and the module `tree_sitter` (configurable; the code-intelligence service's by
 *  default), and the grammars, which are this release's own (grammars/, named with their hashes in grammars.json). All there, or null. */
export function parserRuntime(opts = {}) {
  const base = opts.base ?? process.env.UEG_PARSER_BASE ?? path.join(os.homedir(), ".local/share/opencode-services/code-intelligence")
  const python = opts.python ?? process.env.UEG_PARSER_PYTHON ?? path.join(base, "python/bin/python3.12")
  const site = opts.site ?? process.env.UEG_PARSER_SITE ?? path.join(base, "payload/site-packages")
  const grammars = opts.grammars ?? process.env.UEG_GRAMMARS ?? path.join(HERE, "grammars")
  const there = (p) => fs.existsSync(p)
  return there(python) && there(path.join(site, "tree_sitter")) && there(grammars) && Object.keys(GRAMMARS).every((f) => there(path.join(grammars, f))) ? { python, site, grammars } : null
}
const GRAMMARS = JSON.parse(fs.readFileSync(path.join(HERE, "grammars.json"), "utf8")).files

/** Parse many files' bytes with tree-sitter in one process: [{id, lang, bytes}] → Map id → {items, coverage, errors}. */
export async function parseCode(batch, opts = {}) {
  const out = new Map()
  if (!batch.length) return out
  const rt = parserRuntime(opts)
  if (!rt) {
    for (const b of batch) out.set(b.id, { items: [], coverage: "unavailable", errors: 0, error: "no tree-sitter runtime: the code-intelligence payload (UEG_PARSER_BASE) or this release's grammars/ are not there" })
    return out
  }
  // -I (isolated: no PYTHONPATH, no user site, no script dir on the path): the parser's module path is added explicitly
  const p = Bun.spawn({
    cmd: [rt.python, "-I", "-c", `import sys; sys.path.insert(0, ${JSON.stringify(rt.site)}); sys.argv=["ueg_parse", ${JSON.stringify(rt.grammars)}]; exec(open(${JSON.stringify(path.join(HERE, "adapters", "ueg_parse.py"))}).read())`],
    stdin: "pipe", stdout: "pipe", stderr: "ignore",
    env: { PATH: process.env.PATH ?? "/usr/bin:/bin", PYTHONDONTWRITEBYTECODE: "1" },
  })
  const timer = setTimeout(() => p.kill(), opts.timeoutMs ?? 120000)
  for (const b of batch) p.stdin.write(JSON.stringify({ id: b.id, lang: b.lang, b64: Buffer.from(b.bytes).toString("base64") }) + "\n")
  p.stdin.end()
  const text = await new Response(p.stdout).text()
  await p.exited
  clearTimeout(timer)
  for (const line of text.split("\n")) {
    if (!line.trim()) continue
    try {
      const r = JSON.parse(line)
      out.set(r.id, { items: r.items, coverage: r.coverage, errors: r.errors, ...(r.error ? { error: r.error } : {}) })
    } catch {}
  }
  for (const b of batch) if (!out.has(b.id)) out.set(b.id, { items: [], coverage: "failed", errors: 1, error: "no answer from the parser" })
  return out
}

const enc = new TextEncoder()
/** Byte offset of each character index boundary we need: for UTF-8 ranges from string positions. */
const byteLen = (s) => enc.encode(s).length
/**
 * The byte length of each line of the bytes as they are (split at \n). Offsets come from these, never from the decoded text:
 * an invalid byte decodes to U+FFFD, three bytes, and every range after it would point at the wrong bytes (Codex on UEG).
 */
const lineBytes = (bytes) => {
  const b = Buffer.from(bytes)
  const out = []
  let from = 0
  for (let i = b.indexOf(10); i !== -1; i = b.indexOf(10, from)) out.push(i - from), (from = i + 1)
  out.push(b.length - from)
  return out
}

/**
 * Markdown: sections by ATX heading (# … ######), nested by level, and paragraphs inside them (blank-line separated,
 * fenced code blocks kept whole). Each element's range is in bytes of the given text.
 */
export function parseMarkdown(bytes) {
  const src = Buffer.from(bytes).toString("utf8")
  const lines = src.split("\n")
  const raw = lineBytes(bytes)
  const items = []
  const stack = [] // open sections: {index, level}
  const offs = []
  let b = 0
  for (const n of raw) offs.push(b), (b += n + 1)
  const total = bytes.length
  const close = (level, endByte, endLine) => {
    while (stack.length && stack.at(-1).level >= level) {
      const s = stack.pop()
      items[s.index].end = endByte
      items[s.index].line_to = endLine
    }
  }
  const paths = new Map()
  const add = (item) => {
    const base = (item.parent >= 0 ? items[item.parent].path + "/" : "") + item.name
    const n = (paths.get(base) ?? 0) + 1
    paths.set(base, n)
    items.push({ ...item, path: n === 1 ? base : `${base}#${n}` })
    return items.length - 1
  }
  let para = null
  let fence = false
  const endPara = (i) => {
    if (!para) return
    const parent = stack.length ? stack.at(-1).index : -1
    const start = offs[para.from]
    const end = offs[i - 1] + raw[i - 1]
    const first = lines[para.from].trim().slice(0, 60)
    add({ kind: para.code ? "code_block" : "paragraph", name: `¶${para.n}`, start, end, line_from: para.from + 1, line_to: i, parent, sig: `${para.code ? "code" : "paragraph"} ${first}` })
    para = null
  }
  let count = 0
  lines.forEach((line, i) => {
    if (/^\s*(```|~~~)/.test(line)) {
      if (!fence) endPara(i), (para = { from: i, n: ++count, code: true }), (fence = true)
      else fence = false
      return
    }
    if (fence) return
    const h = line.match(/^(#{1,6})\s+(.*?)\s*#*\s*$/)
    if (h) {
      endPara(i)
      const level = h[1].length
      close(level, offs[i] > 0 ? offs[i] - 1 : 0, i)
      const parent = stack.length ? stack.at(-1).index : -1
      const idx = add({ kind: "section", name: h[2] || `h${level}`, start: offs[i], end: total, line_from: i + 1, line_to: lines.length, parent, sig: `section h${level} ${h[2]}` })
      stack.push({ index: idx, level })
      count = 0
      return
    }
    if (!line.trim()) return endPara(i)
    if (!para) para = { from: i, n: ++count, code: false }
  })
  endPara(lines.length)
  close(0, total, lines.length)
  return { items, coverage: "parsed", errors: 0 }
}

/** Plain text: paragraphs (blank-line separated). */
export function parseText(bytes) {
  const src = Buffer.from(bytes).toString("utf8")
  const items = []
  let b = 0
  let start = null
  let from = 0
  let n = 0
  const lines = src.split("\n")
  const raw = lineBytes(bytes)
  lines.forEach((line, i) => {
    const len = raw[i]
    if (line.trim() && start === null) (start = b), (from = i)
    if (!line.trim() && start !== null) {
      items.push({ kind: "paragraph", name: `¶${++n}`, path: `¶${n}`, start, end: b - 1, line_from: from + 1, line_to: i, parent: -1, sig: `paragraph ${lines[from].trim().slice(0, 60)}` })
      start = null
    }
    b += len + 1
  })
  if (start !== null) items.push({ kind: "paragraph", name: `¶${++n}`, path: `¶${n}`, start, end: bytes.length, line_from: from + 1, line_to: lines.length, parent: -1, sig: `paragraph ${lines[from].trim().slice(0, 60)}` })
  return { items, coverage: "parsed", errors: 0 }
}

const DOCS_PY = path.join(HERE, "adapters", "ueg_docs.py")
const docsPython = (opts = {}) => opts.docsPython ?? process.env.UEG_DOCS_PYTHON ?? "/usr/bin/python3"
// -E: no PYTHON* variables; -P: neither the script's folder nor the working folder on the module path (user site kept: that is
// where PyMuPDF and Pillow are installed)
const docsCmd = (opts) => [docsPython(opts), "-E", "-P", DOCS_PY]

/** Parse documents and media by path, each checked against the sha its bytes were hashed to: [{id, doc, abs, sha}]. */
export async function parseDocs(batch, opts = {}) {
  const out = new Map()
  if (!batch.length) return out
  if (!fs.existsSync(docsPython(opts))) {
    for (const b of batch) out.set(b.id, { items: [], coverage: "unavailable", errors: 0, error: "no document runtime: /usr/bin/python3 with the document libraries" })
    return out
  }
  const p = Bun.spawn({ cmd: docsCmd(opts), stdin: "pipe", stdout: "pipe", stderr: "ignore", env: { PATH: process.env.PATH ?? "/usr/bin:/bin", HOME: os.homedir(), PYTHONDONTWRITEBYTECODE: "1" } })
  const timer = setTimeout(() => p.kill(), opts.timeoutMs ?? 600000)
  for (const b of batch) p.stdin.write(JSON.stringify({ op: "parse", id: b.id, kind: b.doc, path: b.abs, sha: b.sha }) + "\n")
  p.stdin.end()
  const text = await new Response(p.stdout).text()
  await p.exited
  clearTimeout(timer)
  for (const line of text.split("\n")) {
    if (!line.trim()) continue
    try {
      const r = JSON.parse(line)
      out.set(r.id, { items: r.items, coverage: r.coverage, errors: r.errors, ...(r.error ? { error: r.error } : {}) })
    } catch {}
  }
  for (const b of batch) if (!out.has(b.id)) out.set(b.id, { items: [], coverage: "failed", errors: 1, error: "no answer from the document adapter" })
  return out
}

/** One element's content of a document or media file, now (synchronously): Buffer, or {why}. Checked against `sha`. */
export function extractDoc({ doc, abs, sha, loc }, opts = {}) {
  if (!fs.existsSync(docsPython(opts))) return { why: "unavailable" }
  const r = Bun.spawnSync({ cmd: docsCmd(opts), stdin: Buffer.from(JSON.stringify({ op: "extract", id: 1, kind: doc, path: abs, sha, loc }) + "\n"),
    stdout: "pipe", stderr: "ignore", timeout: opts.timeoutMs ?? 300000, env: { PATH: process.env.PATH ?? "/usr/bin:/bin", HOME: os.homedir(), PYTHONDONTWRITEBYTECODE: "1" } })
  try {
    const a = JSON.parse(r.stdout.toString().split("\n")[0])
    return a.content_b64 != null ? Buffer.from(a.content_b64, "base64") : { why: a.why ?? "unavailable" }
  } catch {
    return { why: "unavailable" }
  }
}

/** Parse a batch of files: [{id, file, bytes, abs?, sha?}] → Map id → {adapter, items, coverage, errors}. */
export async function parseAll(batch, opts = {}) {
  const out = new Map()
  const code = []
  const docs = []
  for (const b of batch) {
    // one decision, the sync's when it made one: the adapter named for these bytes reads them
    const name = b.adapter ?? adapterName(b.file, b.bytes, opts)
    if (name.startsWith("doc:")) {
      if (b.abs && b.sha) docs.push({ id: b.id, doc: name.slice(4), abs: b.abs, sha: b.sha })
      else out.set(b.id, { adapter: name, items: [], coverage: "unavailable", errors: 0 })
    } else if (name.startsWith("tree-sitter:")) code.push({ id: b.id, lang: name.slice(12), bytes: b.bytes, adapter: name })
    else if (name === "markdown") out.set(b.id, { adapter: name, ...parseMarkdown(b.bytes) })
    else if (name === "text") out.set(b.id, { adapter: name, ...parseText(b.bytes) })
    else out.set(b.id, { adapter: name, items: [], coverage: name === "file:large" ? "file-only:large" : name === "file:binary" ? "file-only:binary" : "file-only", errors: 0 })
  }
  const [parsed, parsedDocs] = await Promise.all([parseCode(code, opts), parseDocs(docs, opts)])
  for (const c of code) out.set(c.id, { adapter: c.adapter, ...parsed.get(c.id) })
  for (const d of docs) out.set(d.id, { adapter: `doc:${d.doc}`, ...parsedDocs.get(d.id) })
  return out
}
