// Current code truth for JS/TS via the TypeScript LanguageService (the engine behind tsserver/LSP).
// JSON-lines protocol on stdin/stdout. Every query re-stats files and re-reads changed ones, so answers
// reflect the current worktree including uncommitted edits. Only statically resolvable relations are
// reported; dynamic dispatch stays UNKNOWN (never guessed).
import { createRequire } from "node:module";
import { readFileSync, readdirSync, existsSync, realpathSync } from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";

const require = createRequire(import.meta.url);
const ts = require(process.env.ENGMEM_TYPESCRIPT || "typescript");
const EXT = /\.(ts|tsx|mts|cts|js|jsx|mjs|cjs)$/;
const SKIP = new Set(["node_modules", ".git", "dist", "build", "out", ".next", "coverage", ".codegraph", ".venv", "__pycache__"]);
const MAX_FILES = Number(process.env.ENGMEM_CODE_MAX_FILES || 4000);
const HASH = data => createHash('sha256').update(data).digest('hex');
function manifest(root) {
  // Python and TS use one inspected-hop policy; this helper never executes source.
  const child=spawnSync(process.env.ENGMEM_SNAPSHOT_PYTHON || 'python3',
    ['-B','-m','engmem.code.snapshotworker'], {
      input:JSON.stringify({root,max_files:MAX_FILES}), encoding:'utf8',
      cwd:process.env.ENGMEM_PACKAGE_ROOT, maxBuffer:16*1024*1024,
      env:{...process.env,PYTHONDONTWRITEBYTECODE:'1',PYTHONPATH:process.env.ENGMEM_PACKAGE_ROOT},
    });
  if(child.error || child.status!==0) throw Error('source_snapshot_worker_failed');
  const result=JSON.parse(child.stdout);
  if(!result.ok) throw Error(result.error);
  return result;
}
function walk(root,snapshot) {
  // Source aliases are evidence only. One target gets one semantic program entry.
  return snapshot.physical_files.filter(f=>EXT.test(f)).map(f=>path.join(root,f)).sort();
}

function compilerProjects(root,snapshot,name) {
  const all=walk(root,snapshot), matched=all.filter(f=>new RegExp(`\\b${name.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')}\\b`).test(readFileSync(f,'utf8')));
  const scopes=new Set();
  for(const f of matched) {
    let dir=path.dirname(f), scope=root;
    while(dir!==root && dir.startsWith(root+path.sep)) {
      if(snapshot.hashes[path.relative(root,path.join(dir,'tsconfig.json'))]) {scope=dir;break;}
      dir=path.dirname(dir);
    }
    scopes.add(scope);
  }
  if(!scopes.size) scopes.add(root);
  return {roots:[...scopes].sort(),files:all.filter(f=>[...scopes].some(dir=>f.startsWith(dir+path.sep)))};
}

class Project {
  constructor(root, selection, before) {
    this.root = root;
    this.before = before;
    this.versions = new Map();
    this.snapshots = new Map();
    this.files = selection.files;
    this.compilerProjectRoots=selection.roots;
    let options = { allowJs: true, checkJs: false, noEmit: true, target: ts.ScriptTarget.ESNext, module: ts.ModuleKind.ESNext,
      moduleResolution: ts.ModuleResolutionKind.Bundler, jsx: ts.JsxEmit.Preserve, skipLibCheck: true, resolveJsonModule: true,
      allowImportingTsExtensions: true, noResolve: false, types: [] };
    const cfg = ts.findConfigFile(root, existsSync, "tsconfig.json");
    if (cfg && path.dirname(cfg) === root) {
      const parsed = ts.parseJsonConfigFileContent(ts.readConfigFile(cfg, ts.sys.readFile).config, ts.sys, root);
      options = { ...parsed.options, ...{ allowJs: true, noEmit: true, skipLibCheck: true, types: [] } };
    }
    this.options = options;
    const host = {
      getScriptFileNames: () => this.files,
      getScriptVersion: f => this.version(f),
      getScriptSnapshot: f => this.snapshot(f),
      getCurrentDirectory: () => root,
      getCompilationSettings: () => this.options,
      getDefaultLibFileName: o => ts.getDefaultLibFilePath(o),
      fileExists: ts.sys.fileExists, readFile: ts.sys.readFile, readDirectory: ts.sys.readDirectory,
      directoryExists: ts.sys.directoryExists, getDirectories: ts.sys.getDirectories,
      realpath: f => this.before.source_evidence[path.relative(root,f)]?.resolved_realpath || ts.sys.realpath(f),
      resolveModuleNames: (names,containingFile) => names.map(name => {
        const resolved=ts.resolveModuleName(name,containingFile,this.options,host).resolvedModule;
        if(!resolved) return undefined;
        const relative=path.relative(root,resolved.resolvedFileName);
        let evidence=this.before.source_evidence[relative];
        if(!evidence) {
          // Workspace packages may resolve through node_modules links, but only
          // a target already admitted in the repo snapshot can enter this program.
          let physical;
          try {physical=realpathSync(resolved.resolvedFileName);} catch {return undefined;}
          evidence=this.before.source_evidence[path.relative(root,physical)];
        }
        // External package type universes are outside this code-truth scope.
        // Their calls remain UNKNOWN; do not load arbitrary dependency symlinks.
        return evidence ? {...resolved,resolvedFileName:evidence.resolved_realpath} : undefined;
      }),
    };
    this.ls = ts.createLanguageService(host, ts.createDocumentRegistry());
  }
  version(f) {
    try { return HASH(readFileSync(f)); } catch { return "missing"; }
  }
  snapshot(f) {
    const v = this.version(f);
    const hit = this.snapshots.get(f);
    if (hit && hit.v === v) return hit.s;
    if (v === "missing") return undefined;
    const text = readFileSync(f, "utf8");
    const s = ts.ScriptSnapshot.fromString(text);
    this.snapshots.set(f, { v, s, hash: createHash("sha256").update(text).digest("hex") });
    return s;
  }
  refresh() {
    // New/deleted files in the worktree are picked up on every query.
    this.files = walk(this.root,manifest(this.root));
    for (const f of [...this.snapshots.keys()]) if (!this.files.includes(f)) this.snapshots.delete(f);
  }
  loc(file, pos) {
    const sf = this.ls.getProgram().getSourceFile(file);
    const lc = sf.getLineAndCharacterOfPosition(pos);
    return { file: path.relative(this.root, file), line: lc.line + 1, col: lc.character + 1,
      text: sf.text.split("\n")[lc.line].trim().slice(0, 160) };
  }
  declarations(name) {
    const items = this.ls.getNavigateToItems(name, 50, undefined, true, false);
    return items.filter(i => i.name === name && !i.fileName.includes("node_modules") && this.files.includes(i.fileName))
      .map(i => {
        // Point at the declared identifier, not the span start (which may be "export"/"async"/modifiers).
        const text = this.ls.getProgram().getSourceFile(i.fileName).text;
        const at = text.indexOf(i.name, i.textSpan.start);
        const pos = at >= 0 && at < i.textSpan.start + i.textSpan.length ? at : i.textSpan.start;
        return { name: i.name, kind: i.kind, container: i.containerName, file: i.fileName, pos };
      });
  }
  hierarchyItems(file, pos) {
    const r = this.ls.prepareCallHierarchy(file, pos);
    return !r ? [] : Array.isArray(r) ? r : [r];
  }
  callers(file, pos) {
    const out = [];
    for (const item of this.hierarchyItems(file, pos))
      for (const c of this.ls.provideCallHierarchyIncomingCalls(item.file, item.selectionSpan.start) || [])
        out.push({ name: c.from.name, kind: c.from.kind, container: c.from.containerName, ...this.loc(c.from.file, c.from.selectionSpan.start),
          calls: c.fromSpans.map(s => this.loc(c.from.file, s.start).line), _file: c.from.file, _pos: c.from.selectionSpan.start });
    return out;
  }
  callees(file, pos) {
    const out = [];
    for (const item of this.hierarchyItems(file, pos))
      for (const c of this.ls.provideCallHierarchyOutgoingCalls(item.file, item.selectionSpan.start) || []) {
        const external = c.to.file.includes("node_modules") || !this.files.includes(c.to.file);
        out.push({ name: c.to.name, kind: c.to.kind, container: c.to.containerName, external,
          ...(external ? { file: path.basename(c.to.file) } : this.loc(c.to.file, c.to.selectionSpan.start)),
          _file: c.to.file, _pos: c.to.selectionSpan.start });
      }
    return out;
  }
  references(file, pos) {
    const refs = this.ls.getReferencesAtPosition(file, pos) || [];
    return refs.filter(r => this.files.includes(r.fileName)).map(r => ({ ...this.loc(r.fileName, r.textSpan.start), write: !!r.isWriteAccess }));
  }
  impact(file, pos, depth) {
    const seen = new Map();
    let frontier = [{ file, pos, d: 0 }];
    while (frontier.length) {
      const next = [];
      for (const n of frontier) {
        if (n.d >= depth) continue;
        for (const c of this.callers(n.file, n.pos)) {
          const key = `${c._file}:${c._pos}`;
          if (seen.has(key)) continue;
          seen.set(key, { name: c.name, kind: c.kind, container: c.container, file: c.file, line: c.line, depth: n.d + 1 });
          next.push({ file: c._file, pos: c._pos, d: n.d + 1 });
        }
      }
      frontier = next;
    }
    return [...seen.values()];
  }
  path(fromFile, fromPos, toFile, toPos, depth = 6) {
    // Shortest outgoing-call path from -> to (static edges only).
    const start = `${fromFile}:${fromPos}`, goal = `${toFile}:${toPos}`;
    const prev = new Map([[start, null]]);
    let frontier = [{ file: fromFile, pos: fromPos }];
    for (let d = 0; d < depth && frontier.length; d++) {
      const next = [];
      for (const n of frontier)
        for (const c of this.callees(n.file, n.pos)) {
          if (c.external) continue;
          const key = `${c._file}:${c._pos}`;
          if (prev.has(key)) continue;
          prev.set(key, { from: `${n.file}:${n.pos}`, name: c.name, file: c.file, line: c.line });
          if (key === goal) {
            const out = [];
            for (let k = key; prev.get(k); k = prev.get(k).from) out.unshift(prev.get(k));
            return out;
          }
          next.push({ file: c._file, pos: c._pos });
        }
      frontier = next;
    }
    return null;
  }
  fileHashes(files) {
    return Object.fromEntries([...new Set(files)].map(f => [path.relative(this.root, f), this.snapshots.get(f)?.hash]));
  }
}

const projects = new Map();
function project(root,name) {
  root=realpathSync(root);
  // A changed config/dependency rebuilds the language service, including same-size
  // edits with preserved mtime. Keep at most two isolated worktree programs.
  const current=manifest(root);
  const selection=compilerProjects(root,current,name);
  const key=JSON.stringify([root,selection.roots]);
  let p = projects.get(key);
  const changed=p && (JSON.stringify(current)!==JSON.stringify(p.before)||[...p.snapshots].some(([f,s])=>p.version(f)!==s.hash));
  if(changed) {p.ls.dispose();projects.delete(key);p=null;}
  if (!p) { p = new Project(root,selection,current); projects.set(key, p); }
  while(projects.size>2) {const first=projects.keys().next().value;projects.get(first).ls.dispose();projects.delete(first);}
  return p;
}
const strip = list => list.map(({ _file, _pos, ...rest }) => rest);

function handle(req) {
  if(typeof req.root!=='string'||typeof req.name!=='string'||!Number.isInteger(req.depth??2)||(req.depth??2)<1||(req.depth??2)>8) throw Error('invalid_query');
  const p = project(req.root,req.name);
  const t0 = performance.now();
  if (req.op === "declarations") return { items: p.declarations(req.name).map(d => ({ ...d, ...p.loc(d.file, d.pos), file: path.relative(p.root, d.file) })) };
  const decls = p.declarations(req.name);
  if (!decls.length) return { found: false, name: req.name };
  const results = [];
  for (const d of decls.slice(0, req.limit || 3)) {
    const r = { name: d.name, kind: d.kind, container: d.container, definition: p.loc(d.file, d.pos) };
    if (req.op === "context" || req.op === "callers") r.callers = strip(p.callers(d.file, d.pos));
    if (req.op === "context" || req.op === "callees") r.callees = strip(p.callees(d.file, d.pos));
    if (req.op === "context" || req.op === "references") r.references = p.references(d.file, d.pos).slice(0, 200);
    if (req.op === "context" || req.op === "impact") r.impact = p.impact(d.file, d.pos, req.depth || 3);
    if ((req.op === "path" || req.op === "context") && req.to) {
      const t = p.declarations(req.to)[0];
      r.path = t ? p.path(d.file, d.pos, t.file, t.pos, req.depth || 6) : null;
    }
    results.push(r);
  }
  const after=manifest(p.root);
  if(JSON.stringify(after)!==JSON.stringify(p.before)||[...p.snapshots].some(([f,s])=>p.version(f)!==s.hash)) throw Error('source_changed_during_query');
  // All project inputs plus compiler-loaded external dependencies are hashed.
  const consulted={...after.hashes};
  for(const [f,s] of p.snapshots) consulted[path.relative(p.root,f)]=s.hash;
  const ordered=Object.fromEntries(Object.entries(consulted).sort(([a],[b])=>a.localeCompare(b)));
  return { found: true, results, files: p.files.length, consulted:ordered, manifest_hash:HASH(JSON.stringify({consulted:ordered,snapshot_identity:after.manifest_hash})),
    source_evidence:after.source_evidence, snapshot_identity:after.manifest_hash,
    compiler_project_roots:p.compilerProjectRoots.map(f=>path.relative(p.root,f)||'.'), compiler_project_source_count:p.files.length,
    files_considered:Object.keys(after.hashes).length, qualified_symlink_count:after.qualified_symlink_count, rejected_symlink_count:0,
    logical_code_source_count:after.logical_code_source_count, physical_code_source_count:after.physical_code_source_count,
    configuration_file_count:after.configuration_file_count, compiler_dependency_count:Object.keys(ordered).length-Object.keys(after.hashes).length,
    worker_identity:{pid:process.pid,executable:process.execPath,node_version:process.version,typescript_version:ts.version,
      source_sha256:HASH(readFileSync(new URL(import.meta.url)))},
    frontend:'typescript-languageservice-'+ts.version, complete:false, ambiguity:decls.length>1,
    unknowns:[{kind:'runtime_dispatch_not_proven'},{kind:'external_package_type_inference_not_proven'},
      {kind:'cross_compiler_project_edges_not_proven'}],ms: Math.round(performance.now() - t0) };
}

const rl = readline.createInterface({ input: process.stdin });
rl.on("line", line => {
  let req;
  try { req = JSON.parse(line); } catch { return; }
  let res;
  try { res = { id: req.id, ok: true, ...handle(req) }; }
  catch (e) { res = { id: req?.id, ok: false, error: String(e?.message ?? e).slice(0, 200) }; }
  process.stdout.write(JSON.stringify(res) + "\n");
});
