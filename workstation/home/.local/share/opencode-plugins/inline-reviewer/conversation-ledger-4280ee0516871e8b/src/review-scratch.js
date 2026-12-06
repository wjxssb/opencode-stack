// Reviewer scratch: disposable per-round writable workspace + filesystem-isolated execution.
//
// Security model (this module is the boundary; shell classifiers are only
// defense-in-depth):
//
//   audited workspace  -> mounted READ-ONLY in the sandbox (EROFS), or, when a check asks for
//                         workspace "overlay", a copy-on-write view of it: the command may write
//                         into the tree and every write lands in a per-round upper layer, never in
//                         the real files
//   review scratch     -> the ONLY writable area besides that upper layer (per review round, disposable)
//   host runtime/libs  -> READ-ONLY
//   network            -> not available
//   extra host state   -> HOME/TMPDIR/XDG_* redirected into scratch
//
// The overlay exists because a read-only tree cannot run most real test suites: they write caches, build
// output, snapshots and temporary files next to the code, and a reviewer that cannot run the tests can only
// take the worker's word for them. The mount is an unprivileged overlayfs made in a private mount namespace
// around the same Bubblewrap sandbox (this host's bubblewrap has no overlay option of its own); the sandbox
// inside runs without capabilities, as before. Inside it the layers themselves are hidden (their merged mount
// point would show the whole tree without the secret masks), and a round's overlay runs take turns: its one
// upper layer serves one mount at a time.
//
// `review_scratch_write` / `review_scratch_edit` validate every path against
// the scratch root segment by segment (canonical containment, no `..`, no
// absolute paths, no symlink traversal, no symlink targets). The sandbox for
// `review_scratch_exec` enforces the workspace boundary at the mount layer;
// no command classifier participates in the security decision.
//
// The manager owns: scratch root layout, path security, quotas, timeouts,
// receipts, lazy creation and cleanup. Nothing here trusts model input for
// session identity; callers pass host-provided identity.

import { spawn } from "node:child_process";
import { checkReviewerTool } from "./permissions.js";
import { captureWorkspaceEvidence } from "./workspace-evidence.js";
import { workspaceObservationStatus } from "./workspace-observation.js";
import { createHash } from "node:crypto";
import fs from "node:fs/promises";
import { constants as FS, realpathSync, statSync } from "node:fs";
import os from "node:os";
import path from "node:path";

export const REVIEW_SCRATCH_WRITE_TOOL = "review_scratch_write";
export const REVIEW_SCRATCH_EDIT_TOOL = "review_scratch_edit";
export const REVIEW_SCRATCH_EXEC_TOOL = "review_scratch_exec";
export const REVIEW_CHECK_TOOL = "review_check";
export const REVIEW_SCRATCH_TOOLS = Object.freeze([
  REVIEW_SCRATCH_WRITE_TOOL,
  REVIEW_SCRATCH_EDIT_TOOL,
  REVIEW_SCRATCH_EXEC_TOOL,
  REVIEW_CHECK_TOOL,
]);

/** Bubblewrap binary (override for tests or non-standard installs). */
export const DEFAULT_BWRAP_PATH = process.env.REVIEW_SCRATCH_BWRAP_PATH || "/usr/bin/bwrap";
/** Marker proving plugin ownership before any cleanup deletes a directory. */
export const SCRATCH_MARKER = ".opencode-inline-reviewer-scratch.json";
const SCRATCH_PLUGIN_ID = "opencode-inline-reviewer";

const DEFAULT_TTL_MS = 24 * 60 * 60 * 1000;
const DEFAULT_LIMITS = Object.freeze({
  maxBytes: 64 * 1024 * 1024,
  maxFiles: 256,
  maxFileBytes: 8 * 1024 * 1024,
  execTimeoutMs: 120_000,
  // One command; the round's budget (review-budget.js) bounds the sum.
  maxExecTimeoutMs: 600_000,
  outputTailBytes: 48 * 1024,
  // What a round's overlay runs may leave in the upper layer before further overlay runs are refused.
  overlayMaxBytes: 2 * 1024 * 1024 * 1024,
});
export const WORKSPACE_MODES = Object.freeze(["ro", "overlay"]);
const OVERLAY_TOOLS = Object.freeze({ unshare: "/usr/bin/unshare", setpriv: "/usr/bin/setpriv", mount: "/usr/bin/mount" });
const OVERLAY_SAMPLE = 20;
const OVERLAY_WALK_MAX = 5000;
const MAX_COMMAND_CHARS = 100_000;
const MAX_RELATIVE_PATH_CHARS = 512;
const SCRATCH_SUBDIRS = ["home", "tmp", "cache", "config", "data"];

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

function nowIso(now = Date.now()) {
  return new Date(now).toISOString();
}

function firstString(obj, keys) {
  if (!isPlainObject(obj)) return null;
  for (const key of keys) {
    const value = obj[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return null;
}

/** Default scratch base: tmpfs when available (disposable), else the host tmp. */
export function defaultScratchBase(env = process.env) {
  if (typeof env.REVIEW_SCRATCH_ROOT === "string" && env.REVIEW_SCRATCH_ROOT.length > 0) {
    return path.resolve(env.REVIEW_SCRATCH_ROOT);
  }
  if (os.platform() === "linux") return "/dev/shm/opencode-inline-reviewer";
  return path.join(os.tmpdir(), "opencode-inline-reviewer-scratch");
}

/**
 * Validate a scratch-relative path. Never resolves or touches the disk.
 * Rejects empty values, absolute paths, NUL bytes, backslashes, `.`/`..`
 * segments, empty segments and over-long values.
 */
export function validateScratchRelativePath(relative) {
  if (typeof relative !== "string" || relative.length === 0) {
    return { ok: false, reason: "path must be a non-empty string" };
  }
  if (relative.length > MAX_RELATIVE_PATH_CHARS) {
    return { ok: false, reason: `path exceeds ${MAX_RELATIVE_PATH_CHARS} characters` };
  }
  if (relative.includes("\u0000")) return { ok: false, reason: "path contains a NUL byte" };
  if (relative.includes("\\")) return { ok: false, reason: "path must use '/' separators" };
  if (relative.startsWith("/")) return { ok: false, reason: "absolute paths are not allowed in scratch" };
  const segments = relative.split("/");
  for (const segment of segments) {
    if (segment === "." || segment === "..") {
      return { ok: false, reason: `'${segment}' path segment is not allowed in scratch` };
    }
    if (segment === "") return { ok: false, reason: "empty path segment is not allowed" };
  }
  return { ok: true, reason: "scratch-relative path" };
}

/**
 * Resolve a scratch-relative path against `root` and prove the result stays
 * inside it (string level; symlink containment happens in ensureParentChain).
 */
export function resolveScratchPath(root, relative) {
  const validation = validateScratchRelativePath(relative);
  if (!validation.ok) return { ok: false, reason: validation.reason };
  const canonicalRoot = path.resolve(root);
  const resolved = path.resolve(canonicalRoot, relative);
  if (resolved !== canonicalRoot && !resolved.startsWith(canonicalRoot + path.sep)) {
    return { ok: false, reason: "resolved path escapes the scratch root" };
  }
  return { ok: true, path: resolved, segments: relative.split("/") };
}

/**
 * Walk a relative path from the scratch root, creating missing directories
 * one segment at a time. Existing segments must be real directories — a
 * symlink anywhere in the chain is refused (it could point outside scratch).
 * Never uses recursive mkdir, which would follow such a symlink.
 *
 * Returns { ok, path, parent } where `path` is the final target and `parent`
 * its verified real directory.
 */
export async function ensureParentChain(root, relative) {
  const resolved = resolveScratchPath(root, relative);
  if (!resolved.ok) return resolved;
  const canonicalRoot = path.resolve(root);
  let current = canonicalRoot;
  const directories = resolved.segments.slice(0, -1);
  for (const segment of directories) {
    current = path.join(current, segment);
    let stats = null;
    try {
      stats = await fs.lstat(current);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
    if (stats === null) {
      await fs.mkdir(current, { mode: 0o700 });
      continue;
    }
    if (stats.isSymbolicLink()) {
      return { ok: false, reason: `path segment '${segment}' is a symlink; refusing to follow it` };
    }
    if (!stats.isDirectory()) {
      return { ok: false, reason: `path segment '${segment}' is not a directory` };
    }
  }
  const parent = path.dirname(resolved.path);
  const realParent = await fs.realpath(parent);
  if (realParent !== canonicalRoot && !realParent.startsWith(canonicalRoot + path.sep)) {
    return { ok: false, reason: "path escapes the scratch root" };
  }
  try {
    const finalStats = await fs.lstat(resolved.path);
    if (finalStats.isSymbolicLink()) {
      return { ok: false, reason: "refusing to write through a symlink inside scratch" };
    }
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  return { ok: true, path: resolved.path, parent };
}

/** Reuse the Review candidate checkpoint, including untracked file bytes.
 * Matching endpoint hashes alone do not prove uninterrupted immutability. */
export async function computeWorkspaceFingerprint(directory) {
  if (typeof directory !== "string" || directory.length === 0) {
    return { method: "unavailable", reason: "no workspace directory" };
  }
  const checkpoint = await captureWorkspaceEvidence(directory);
  return checkpoint.available ? { method: "git-checkpoint-v1", sha256: checkpoint.fingerprint,
    head: checkpoint.head, scope: checkpoint.scope } : { method: "unavailable", reason: checkpoint.reason };
}

/**
 * P8/F migration 3 (2026-10-16): the broad host read (--ro-bind / /) above
 * exposes workstation secrets to review-scratch processes (audit debt #5).
 * mask args are appended after the last mount (workspace and scratch binds): directories become empty tmpfs,
 * files bind /dev/null (exists, reads empty). Derived from
 * opencode-canonical/sandbox maskSecretReads semantics.
 */
// Resolved at call time (os.homedir(): $HOME in production, the isolated home under tests).
// Same list as opencode-canonical/sandbox defaultSecretPaths (bbdfee4).
export const SECRET_MASK_RELATIVE = [
  ".ssh", ".gnupg", ".aws", ".docker", ".netrc", ".git-credentials", ".pypirc",
  ".config/gh", ".config/gcloud", ".local/share/keyrings",
  ".config/google-chrome", ".config/chromium", ".mozilla",
  ".config/opencode/secrets", ".config/opencode/service.json", ".config/opencode/service-canonical.json",
  ".config/opencode/service-local.json", ".local/state/opencode/service.json",
  ".local/share/opencode/auth.json", ".local/share/opencode/mcp-auth.json",
  ".local/state/cwk/protected/secrets", ".config/engineering-memory/secrets", ".local/state/engmem-deb",
  ".local/state/opencode-shared-services", ".local/state/opencode-ssh-bridge",
];

function secretMaskArgs() {
  const out = [];
  const home = os.homedir();
  for (const p of SECRET_MASK_RELATIVE.map((rel) => `${home}/${rel}`)) {
    let isFile = false;
    // Absent paths hide nothing, and bwrap cannot create a mountpoint in the read-only host bind.
    try { isFile = statSync(p).isFile(); } catch { continue; }
    if (isFile) out.push("--ro-bind", "/dev/null", p);
    else out.push("--tmpfs", p);
  }
  return out;
}

/**
 * Bubblewrap filesystem policy (see module header). Exported so tests assert
 * the exact mount policy, and so the runtime never invents its own.
 */
export function buildSandboxInvocation(context, { command, cwd, workspace = "ro" }) {
  const pathValue = `${path.dirname(process.execPath)}:${process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin"}`;
  const scratchHome = `${context.root}/home`;
  const scratchTmp = `${context.root}/tmp`;
  const overlay = workspace === "overlay" ? context.overlay : null;
  if (workspace === "overlay" && !overlay) throw new Error("overlay sandbox requested without a prepared overlay");
  const args = [
      "--die-with-parent",
      "--unshare-all",
      "--new-session",
      "--ro-bind", "/", "/",
      "--dev", "/dev",
      "--proc", "/proc",
      "--tmpfs", "/tmp",
      "--tmpfs", "/run",
      // The audited tree: read-only, or the merged copy-on-write view mounted over its own path
      ...(overlay ? ["--bind", overlay.merged, context.workspaceDir] : ["--ro-bind", context.workspaceDir, context.workspaceDir]),
      "--bind", context.root, context.root,
      // Masks follow the last mount: a workspace that is $HOME (or an ancestor of a masked
      // path) would otherwise be bound over them and re-expose the secrets.
      ...secretMaskArgs(),
      // The overlay's layers are hidden the same way. Through the host bind (or the scratch bind, when the layers
      // are under it) the sandbox would reach the merged mount point and read the whole tree there, unmasked.
      ...(overlay ? ["--tmpfs", overlay.root] : []),
      "--clearenv",
      "--setenv", "PATH", pathValue,
      "--setenv", "HOME", scratchHome,
      "--setenv", "TMPDIR", scratchTmp,
      "--setenv", "XDG_CACHE_HOME", `${context.root}/cache`,
      "--setenv", "XDG_CONFIG_HOME", `${context.root}/config`,
      "--setenv", "XDG_DATA_HOME", `${context.root}/data`,
      "--setenv", "PIP_CACHE_DIR", `${context.root}/cache/pip`,
      "--setenv", "npm_config_cache", `${context.root}/cache/npm`,
      "--setenv", "CARGO_HOME", `${context.root}/data/cargo`,
      "--setenv", "GOPATH", `${context.root}/data/go`,
      "--setenv", "LANG", "C.UTF-8",
      "--setenv", "LC_ALL", "C.UTF-8",
      "--setenv", "TERM", "dumb",
      "--setenv", "WORKSPACE", context.workspaceDir,
      "--setenv", "USER", "reviewer",
      "--setenv", "LOGNAME", "reviewer",
      "--chdir", cwd,
      "--",
      "/bin/bash", "-c", "for fd in /proc/self/fd/*; do n=\"${fd##*/}\"; [ \"$n\" -gt 2 ] 2>/dev/null && eval \"exec $n>&-\" 2>/dev/null; done; eval \"$1\"",
      "--",
      command,
  ];
  const binary = context.bwrapPath || DEFAULT_BWRAP_PATH;
  if (!overlay) return { binary, args };
  // A private user and mount namespace holds the overlay mount; the capabilities that made the mount are dropped
  // before Bubblewrap starts (it refuses to run with any), and the mount goes away with the namespace.
  const option = (value) => String(value).replace(/([\\,:])/g, "\\$1");
  return {
    binary: OVERLAY_TOOLS.unshare,
    args: [
      "--user", "--map-current-user", "--keep-caps", "--mount", "--",
      "/bin/sh", "-c",
      `${OVERLAY_TOOLS.mount} -t overlay overlay -o "lowerdir=$1,upperdir=$2,workdir=$3,userxattr" "$4" && shift 4 && exec ${OVERLAY_TOOLS.setpriv} --ambient-caps=-all --inh-caps=-all -- "$@"`,
      "sh", option(context.workspaceDir), option(overlay.upper), option(overlay.work), overlay.merged,
      binary, ...args,
    ],
  };
}

/** Where a round's overlay layers live: on disk (not the tmpfs scratch: memory is the scarce thing), outside the tree they overlay. */
export function overlayBaseFor(workspaceDir, { env = process.env, uid = process.getuid?.() ?? 0 } = {}) {
  const workspace = path.resolve(workspaceDir);
  // The root already ends in a separator; appending one would give "//", which no path starts with.
  const within = (inner, outer) => inner === outer || inner.startsWith(outer.endsWith(path.sep) ? outer : outer + path.sep);
  // Not in the workspace, and not the workspace itself or one of its ancestors.
  const outside = (dir) => {
    const resolved = path.resolve(dir);
    return !within(resolved, workspace) && !within(workspace, resolved);
  };
  const candidates = [
    typeof env.REVIEW_OVERLAY_ROOT === "string" && env.REVIEW_OVERLAY_ROOT ? env.REVIEW_OVERLAY_ROOT : null,
    path.join(env.XDG_CACHE_HOME || path.join(os.homedir(), ".cache"), "opencode-inline-reviewer", "overlay"),
    path.join("/var/tmp", `opencode-inline-reviewer-${uid}`, "overlay"),
  ].filter(Boolean);
  return candidates.find(outside) ?? null;
}

function outputTail(text, limit) {
  if (text.length <= limit) return { text, truncated: false };
  return { text: text.slice(text.length - limit), truncated: true };
}
/**
 * Quote an arbitrary command for safe embedding inside the logfile pattern.
 * The authoritative command runs directly (no pipeline); only saved-log
 * filtering uses pipelines, and those filter exits are neutralized.
 */
export function buildSafeReviewCommand(command, { excerptLines = 30 } = {}) {
  if (typeof command !== "string" || command.trim().length === 0) {
    throw new TypeError("buildSafeReviewCommand requires a non-empty command string");
  }
  const lines = Number.isSafeInteger(excerptLines) && excerptLines > 0 ? excerptLines : 30;
  // The caller command is embedded via eval-safe single-quote escaping handled
  // by the sandbox bash -c eval layer; we keep it as a separate statement so
  // the authoritative rc is captured before any filter runs.
  return (
    `log=$(mktemp) && ` +
    `(${command}) >"$log" 2>&1; rc=$?; ` +
    `tail -n ${lines} "$log" || true; ` +
    `exit "$rc"`
  );
}

/**
 * Detect a status-masking pipeline: an authoritative-looking command whose
 * stdout is piped into head/tail/grep/tee/wc/sort/awk/sed BEFORE any rc
 * capture. Returns true when the exit status of the pipeline cannot be
 * trusted as the authoritative status.
 */
export function isStatusMaskingPipeline(command) {
  if (typeof command !== "string") return false;
  // Strip trailing rc-capture clauses; only the first pipeline stage matters.
  // Heuristic: authoritative token followed by a pipe into a known filter
  // without an intervening rc=$? capture of the authoritative stage.
  const hasPipeToFilter = /\|\s*(head|tail|grep|tee|wc|sort|awk|sed)\b/.test(command);
  if (!hasPipeToFilter) return false;
  // Safe logfile pattern: authoritative command redirects to a file, rc is
  // captured from THAT redirect (no pipeline), filters touch only the log.
  if (/>>?\s*"\$log"[^|]*2>&1\s*;\s*rc=\$\?/.test(command)) return false;
  if (/set\s+-o\s+pipefail/.test(command)) return false;
  if (/PIPESTATUS\s*\[\s*0\s*\]/.test(command)) return false;
  return /\b(node\s+--test|pytest|cargo\s+test|npm\s+test|bun\s+test|diff|tsc|eslint|cargo\s+build|npm\s+run\s+build)\b/.test(command);
}

/**
 * Run an authoritative check with the logfile pattern inside the existing
 * scratch sandbox. Returns structured evidence that separates the
 * authoritative command status from wrapper/timeout/signal states.
 *
 * @param {object} manager scratch manager
 * @param {object} context active round context
 * @param {object} options { command, timeoutMs, excerptLines, cwd, lane }
 */
export async function runReviewCheck(manager, context, { command, timeoutMs, excerptLines = 30, cwd = ".", lane = "scratch" } = {}) {
  if (!manager || typeof manager.exec !== "function") throw new TypeError("runReviewCheck requires a scratch manager");
  if (!context) throw new TypeError("runReviewCheck requires an active round context");
  if (typeof command !== "string" || command.trim().length === 0) throw new TypeError("runReviewCheck requires a non-empty command");
  const safe = buildSafeReviewCommand(command, { excerptLines });
  const res = await manager.exec(context, { command: safe, cwd, timeoutMs, lane });
  if (!res.ok) return { ok: false, reason: res.reason ?? "exec refused", command };
  const r = res.receipt;
  // With the logfile pattern the wrapper exit IS the authoritative rc, but
  // keep both fields explicit so callers never conflate them.
  const commandExitCode = r.exitCode;
  let status = "failed";
  if (r.timedOut) status = "timed_out";
  else if (r.signal) status = "signal";
  else if (r.error) status = "wrapper_failure";
  else if (commandExitCode === 0) status = "passed";
  else if (commandExitCode === null || commandExitCode === undefined) status = "wrapper_failure";
  return {
    ok: true,
    command,
    safeCommand: safe,
    commandExitCode,
    shellWrapperExitCode: r.exitCode,
    signal: r.signal ?? null,
    timedOut: Boolean(r.timedOut),
    status,
    durationMs: r.durationMs ?? null,
    stdoutTail: r.stdoutTail ?? "",
    stderrTail: r.stderrTail ?? "",
    excerptTruncated: Boolean(r.outputTruncated),
    error: r.error ?? null,
    receipt: r,
  };
}


/**
 * Create the reviewer scratch manager.
 *
 * @param {object} [options]
 * @param {string} [options.scratchBase] base directory for round scratch trees
 * @param {object} [options.limits] resource limits (bytes/files/timeout/ttl)
 * @param {string} [options.bwrapPath] bubblewrap binary
 * @param {Function} [options.logger]
 * @param {() => number} [options.now] clock seam for tests
 */
export function createReviewScratchManager({
  scratchBase = defaultScratchBase(),
  limits = {},
  bwrapPath = DEFAULT_BWRAP_PATH,
  logger = null,
  now = () => Date.now(),
} = {}) {
  const effectiveLimits = { ...DEFAULT_LIMITS, ...(isPlainObject(limits) ? limits : {}) };
  const log = typeof logger === "function" ? logger : null;
  const base = path.resolve(scratchBase);
  /** @type {Map<string, object>} reviewerSessionID -> active round context */
  const active = new Map();
  /** @type {WeakMap<object, Promise<void>>} round context -> the end of its latest overlay run, which the next one waits for */
  const overlayTurns = new WeakMap();
  let lastSweepAt = 0;
  let bwrapAvailable = null;

  function safeSegment(value, label) {
    if (typeof value !== "string" || value.length === 0) throw new Error(`scratch: missing ${label}`);
    const cleaned = value.replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 120);
    if (cleaned.length === 0 || cleaned === "." || cleaned === "..") throw new Error(`scratch: invalid ${label}`);
    return cleaned;
  }

  function roundRootFor({ reviewID, reviewerSessionID, round }) {
    return path.join(
      base,
      safeSegment(reviewID, "reviewID"),
      safeSegment(reviewerSessionID, "reviewerSessionID"),
      `round-${safeSegment(String(round), "round")}`,
    );
  }

  async function sandboxAvailable() {
    if (bwrapAvailable !== null) return bwrapAvailable;
    try {
      await fs.access(bwrapPath, FS.X_OK);
      bwrapAvailable = true;
    } catch {
      bwrapAvailable = false;
    }
    return bwrapAvailable;
  }

  /**
   * Lazy per-round scratch creation. Returns the round context used by the
   * scratch tools and `review_scratch_exec`.
   */
  async function beginRound({ workerSessionID, reviewerSessionID, reviewID, round, workspaceDir, observationID, meter = null } = {}) {
    if (typeof reviewerSessionID !== "string" || reviewerSessionID.length === 0) {
      throw new Error("scratch requires the reviewer session identity");
    }
    if (typeof workspaceDir !== "string" || !path.isAbsolute(workspaceDir)) {
      throw new Error("scratch requires an absolute audited workspace directory");
    }
    const root = roundRootFor({ reviewID: reviewID ?? "review", reviewerSessionID, round: round ?? 1 });
    await fs.mkdir(root, { recursive: true, mode: 0o700 });
    for (const sub of SCRATCH_SUBDIRS) {
      await fs.mkdir(path.join(root, sub), { recursive: true, mode: 0o700 });
    }
    const realWorkspace = realpathSync(path.resolve(workspaceDir));
    await fs.writeFile(
      path.join(root, SCRATCH_MARKER),
      `${JSON.stringify({
        plugin: SCRATCH_PLUGIN_ID,
        schema: 1,
        createdAt: nowIso(now()),
        workerSessionID: workerSessionID ?? null,
        reviewerSessionID,
        reviewID: reviewID ?? null,
        round: round ?? null,
        workspaceDir: realWorkspace,
      })}\n`,
      { mode: 0o600 },
    );
    const context = {
      workerSessionID: workerSessionID ?? null,
      reviewerSessionID,
      reviewID: reviewID ?? null,
      round: round ?? 1,
      workspaceDir: realWorkspace,
      observationID,
      root,
      bwrapPath,
      limits: effectiveLimits,
      createdAt: now(),
      checks: [],
      // The round's budget (review-budget.js): command time is taken from it. null: the manager's own limits only.
      meter,
      overlay: null,
    };
    active.set(reviewerSessionID, context);
    if (log) log("scratch.begin", { reviewID, reviewerSessionID, round, root });
    if (now() - lastSweepAt > 60 * 60 * 1000) {
      lastSweepAt = now();
      void sweepStale().catch(() => {});
    }
    return context;
  }

  function activeFor(reviewerSessionID) {
    return active.get(reviewerSessionID) ?? null;
  }

  async function endRound(reviewerSessionID) {
    const context = active.get(reviewerSessionID);
    active.delete(reviewerSessionID);
    if (!context) return false;
    await removeOverlay(context);
    try {
      await fs.rm(context.root, { recursive: true, force: true });
      if (log) log("scratch.end", { reviewerSessionID, root: context.root });
      return true;
    } catch {
      return false;
    }
  }

  let overlayUsable = null;
  /** Whether this host can mount an unprivileged overlay around the sandbox: tried once, with a real mount. */
  async function overlayAvailable() {
    if (overlayUsable !== null) return overlayUsable;
    overlayUsable = { ok: false, reason: "not probed" };
    for (const tool of Object.values(OVERLAY_TOOLS)) {
      try { await fs.access(tool, FS.X_OK); } catch { overlayUsable = { ok: false, reason: `${tool} is not available` }; return overlayUsable; }
    }
    if (!(await sandboxAvailable())) { overlayUsable = { ok: false, reason: `${bwrapPath} is not executable` }; return overlayUsable; }
    const probe = await fs.mkdtemp(path.join(os.tmpdir(), "opencode-review-overlay-probe-")).catch(() => null);
    if (!probe) { overlayUsable = { ok: false, reason: "no temporary directory for the probe" }; return overlayUsable; }
    try {
      for (const name of ["lower", "upper", "work", "merged"]) await fs.mkdir(path.join(probe, name));
      const outcome = await new Promise((resolve) => {
        const child = spawn(OVERLAY_TOOLS.unshare, ["--user", "--map-current-user", "--keep-caps", "--mount", "--", "/bin/sh", "-c",
          `${OVERLAY_TOOLS.mount} -t overlay overlay -o "lowerdir=$1,upperdir=$2,workdir=$3,userxattr" "$4" && : > "$4/probe"`,
          "sh", path.join(probe, "lower"), path.join(probe, "upper"), path.join(probe, "work"), path.join(probe, "merged")], { stdio: ["ignore", "ignore", "pipe"] });
        let stderr = "";
        child.stderr.on("data", (chunk) => { stderr += chunk; });
        child.on("error", (error) => resolve({ code: null, stderr: String(error?.message ?? error) }));
        child.on("close", (code) => resolve({ code, stderr }));
      });
      const wrote = await fs.access(path.join(probe, "upper", "probe")).then(() => true, () => false);
      overlayUsable = outcome.code === 0 && wrote ? { ok: true }
        : { ok: false, reason: `this host does not allow an unprivileged overlay mount (${String(outcome.stderr).trim().split("\n").at(-1)?.slice(0, 160) || `exit ${outcome.code}`})` };
    } catch (error) {
      overlayUsable = { ok: false, reason: String(error?.message ?? error).slice(0, 160) };
    } finally {
      await removeTree(probe);
    }
    return overlayUsable;
  }

  // overlayfs leaves its work directory without permissions; it has to be opened up before it can be removed.
  async function removeTree(directory) {
    await fs.chmod(path.join(directory, "work", "work"), 0o700).catch(() => {});
    await fs.rm(directory, { recursive: true, force: true }).catch(() => {});
  }

  async function removeOverlay(context) {
    const overlay = context.overlay;
    context.overlay = null;
    if (!overlay) return;
    await removeTree(overlay.root);
    // The review's own folder goes with its last round.
    await fs.rmdir(path.dirname(overlay.root)).catch(() => {});
  }

  /** Overlay layers a crashed or killed host left behind: plugin-owned (by marker) and older than the TTL. */
  async function sweepOverlays(ttlMs) {
    let removed = 0;
    const bases = new Set([overlayBaseFor("/nonexistent-workspace"), path.join("/var/tmp", `opencode-inline-reviewer-${process.getuid?.() ?? 0}`, "overlay")].filter(Boolean));
    for (const base of bases) {
      let reviews = [];
      try { reviews = await fs.readdir(base, { withFileTypes: true }); } catch { continue; }
      for (const review of reviews) {
        if (!review.isDirectory()) continue;
        let rounds = [];
        try { rounds = await fs.readdir(path.join(base, review.name), { withFileTypes: true }); } catch { continue; }
        for (const round of rounds) {
          const root = path.join(base, review.name, round.name);
          if ([...active.values()].some((context) => context.overlay?.root === root)) continue;
          try {
            const marker = JSON.parse(await fs.readFile(path.join(root, SCRATCH_MARKER), "utf8"));
            if (marker?.plugin !== SCRATCH_PLUGIN_ID || marker.kind !== "overlay") continue;
            const age = now() - Date.parse(marker.createdAt ?? 0);
            if (!Number.isFinite(age) || age < ttlMs) continue;
            await removeTree(root);
            removed += 1;
          } catch { /* unreadable or foreign: left alone */ }
        }
        await fs.rmdir(path.join(base, review.name)).catch(() => {});
      }
    }
    return removed;
  }

  /** The round's overlay layers, created on the first overlay run and kept until the round ends. */
  async function prepareOverlay(context) {
    if (context.overlay) return { ok: true, overlay: context.overlay };
    const usable = await overlayAvailable();
    if (!usable.ok) return { ok: false, reason: `workspace overlay unavailable: ${usable.reason}. Run the check with the workspace read-only, or copy what it needs into the scratch.` };
    if (/[\n\0]/.test(context.workspaceDir)) return { ok: false, reason: "workspace overlay unavailable: the workspace path cannot be passed to mount" };
    const base = overlayBaseFor(context.workspaceDir);
    if (!base) return { ok: false, reason: "workspace overlay unavailable: no place for its layers outside the workspace" };
    const root = path.join(base, safeSegment(context.reviewID ?? "review", "reviewID"), `round-${safeSegment(String(context.round), "round")}-${safeSegment(context.reviewerSessionID, "reviewerSessionID").slice(-24)}`);
    try {
      await fs.mkdir(root, { recursive: true, mode: 0o700 });
      const owner = await fs.lstat(base);
      // A shared temporary location: the layers go only into a directory that is this user's own.
      if (owner.isSymbolicLink() || (typeof process.getuid === "function" && owner.uid !== process.getuid())) return { ok: false, reason: "workspace overlay unavailable: its layer directory is not owned by this user" };
      for (const name of ["upper", "work", "merged"]) await fs.mkdir(path.join(root, name), { recursive: true, mode: 0o700 });
      await fs.writeFile(path.join(root, SCRATCH_MARKER), `${JSON.stringify({ plugin: SCRATCH_PLUGIN_ID, schema: 1, createdAt: nowIso(now()), kind: "overlay", workspaceDir: context.workspaceDir, reviewID: context.reviewID ?? null })}\n`, { mode: 0o600 });
    } catch (error) {
      return { ok: false, reason: `workspace overlay unavailable: ${String(error?.code ?? error?.message ?? error).slice(0, 120)}` };
    }
    context.overlay = { root, upper: path.join(root, "upper"), work: path.join(root, "work"), merged: path.join(root, "merged") };
    return { ok: true, overlay: context.overlay };
  }

  /** What the round's overlay runs have written so far: a count, the bytes and a sample of paths (a deletion is a whiteout). */
  async function overlayWrites(context) {
    if (!context.overlay) return null;
    let files = 0, deleted = 0, bytes = 0, walked = 0;
    const sample = [];
    const walk = async (directory, relative) => {
      let entries = [];
      try { entries = await fs.readdir(directory, { withFileTypes: true }); } catch { return; }
      for (const entry of entries) {
        if ((walked += 1) > OVERLAY_WALK_MAX) return;
        const name = relative ? `${relative}/${entry.name}` : entry.name;
        if (entry.isDirectory()) await walk(path.join(directory, entry.name), name);
        else if (entry.isCharacterDevice()) { deleted += 1; if (sample.length < OVERLAY_SAMPLE) sample.push(`deleted: ${name}`); }
        else {
          files += 1;
          try { bytes += (await fs.lstat(path.join(directory, entry.name))).size; } catch {}
          if (sample.length < OVERLAY_SAMPLE) sample.push(name);
        }
      }
    };
    await walk(context.overlay.upper, "");
    return { files, deleted, bytes, sample, ...(walked > OVERLAY_WALK_MAX ? { partial: true } : {}) };
  }

  /** Remove only plugin-owned round directories older than the TTL. */
  async function sweepStale({ ttlMs = effectiveLimits.ttlMs ?? DEFAULT_TTL_MS } = {}) {
    let removed = 0;
    let scanned = 0;
    let reviewDirs = [];
    try {
      reviewDirs = await fs.readdir(base, { withFileTypes: true });
    } catch {
      reviewDirs = [];
    }
    for (const reviewDir of reviewDirs) {
      if (!reviewDir.isDirectory()) continue;
      scanned += 1;
      const reviewPath = path.join(base, reviewDir.name);
      let reviewerDirs = [];
      try { reviewerDirs = await fs.readdir(reviewPath, { withFileTypes: true }); } catch { continue; }
      for (const reviewerDir of reviewerDirs) {
        if (!reviewerDir.isDirectory()) continue;
        const reviewerPath = path.join(reviewPath, reviewerDir.name);
        let rounds = [];
        try { rounds = await fs.readdir(reviewerPath, { withFileTypes: true }); } catch { continue; }
        for (const roundDir of rounds) {
          if (!roundDir.isDirectory()) continue;
          const roundPath = path.join(reviewerPath, roundDir.name);
          try {
            const marker = JSON.parse(await fs.readFile(path.join(roundPath, SCRATCH_MARKER), "utf8"));
            if (marker?.plugin !== SCRATCH_PLUGIN_ID) continue;
            const age = now() - Date.parse(marker.createdAt ?? 0);
            if (!Number.isFinite(age) || age < ttlMs) continue;
            await fs.rm(roundPath, { recursive: true, force: true });
            removed += 1;
          } catch {
            // Unreadable or foreign content is left untouched.
          }
        }
      }
    }
    removed += await sweepOverlays(ttlMs).catch(() => 0);
    if (log && removed > 0) log("scratch.sweep", { removed });
    return { removed, scanned };
  }

  async function statOrNull(target) {
    try { return await fs.stat(target); } catch { return null; }
  }

  async function scratchUsage(root) {
    let files = 0;
    let bytes = 0;
    const walk = async (directory) => {
      let entries = [];
      try { entries = await fs.readdir(directory, { withFileTypes: true }); } catch { return; }
      for (const entry of entries) {
        if (files > effectiveLimits.maxFiles * 4) return;
        if (entry.name === SCRATCH_MARKER) continue;
        const entryPath = path.join(directory, entry.name);
        if (entry.isDirectory()) await walk(entryPath);
        else if (entry.isFile()) {
          files += 1;
          try { bytes += (await fs.stat(entryPath)).size; } catch {}
        }
      }
    };
    await walk(root);
    return { files, bytes };
  }

  /** Write one UTF-8 file inside scratch (quota-checked, symlink-safe). */
  async function writeFile(context, relative, content) {
    if (typeof content !== "string") return { ok: false, reason: "content must be a string" };
    if (Buffer.byteLength(content) > effectiveLimits.maxFileBytes) {
      return { ok: false, reason: `file exceeds the ${effectiveLimits.maxFileBytes}-byte scratch limit` };
    }
    const chain = await ensureParentChain(context.root, relative);
    if (!chain.ok) return chain;
    const previous = await statOrNull(chain.path);
    if (previous && !previous.isFile()) {
      return { ok: false, reason: "target exists and is not a regular file" };
    }
    const usage = await scratchUsage(context.root);
    const delta = Buffer.byteLength(content) - (previous?.size ?? 0);
    if (usage.bytes + delta > effectiveLimits.maxBytes) {
      return { ok: false, reason: `scratch byte quota (${effectiveLimits.maxBytes}) would be exceeded` };
    }
    if (!previous && usage.files + 1 > effectiveLimits.maxFiles) {
      return { ok: false, reason: `scratch file-count quota (${effectiveLimits.maxFiles}) would be exceeded` };
    }
    let handle;
    try {
      handle = await fs.open(chain.path, FS.O_WRONLY | FS.O_CREAT | FS.O_TRUNC | FS.O_NOFOLLOW, 0o600);
    } catch (error) {
      if (error?.code === "ELOOP") return { ok: false, reason: "refusing to write through a symlink inside scratch" };
      throw error;
    }
    try {
      await handle.writeFile(content, "utf8");
    } finally {
      await handle.close();
    }
    return { ok: true, path: relative, bytes: Buffer.byteLength(content), sha256: sha256(content) };
  }

  /** Exact-string edit of one scratch file. */
  async function editFile(context, relative, oldString, newString, replaceAll = false) {
    if (typeof oldString !== "string" || oldString.length === 0) {
      return { ok: false, reason: "oldString must be a non-empty string" };
    }
    if (typeof newString !== "string") return { ok: false, reason: "newString must be a string" };
    const chain = await ensureParentChain(context.root, relative);
    if (!chain.ok) return chain;
    let current;
    try {
      const handle = await fs.open(chain.path, FS.O_RDONLY | FS.O_NOFOLLOW);
      try { current = await handle.readFile("utf8"); } finally { await handle.close(); }
    } catch (error) {
      if (error?.code === "ENOENT") return { ok: false, reason: `scratch file '${relative}' does not exist` };
      if (error?.code === "ELOOP") return { ok: false, reason: "refusing to follow a symlink inside scratch" };
      throw error;
    }
    const first = current.indexOf(oldString);
    if (first === -1) return { ok: false, reason: `oldString was not found in '${relative}'` };
    const second = current.indexOf(oldString, first + oldString.length);
    if (second !== -1 && !replaceAll) {
      return { ok: false, reason: "oldString occurs more than once; provide more context or set replaceAll" };
    }
    const updated = replaceAll
      ? current.split(oldString).join(newString)
      : current.slice(0, first) + newString + current.slice(first + oldString.length);
    const written = await writeFile(context, relative, updated);
    if (!written.ok) return written;
    return { ...written, replacements: replaceAll ? current.split(oldString).length - 1 : 1 };
  }

  /** Run an arbitrary command inside the Bubblewrap sandbox. */
  async function exec(context, { command, cwd = ".", timeoutMs, lane = "scratch", workspace = "ro" } = {}) {
    if (!WORKSPACE_MODES.includes(workspace)) return { ok: false, reason: `workspace must be one of ${WORKSPACE_MODES.join(", ")}` };
    const overlaid = workspace === "overlay";
    if (typeof command !== "string" || command.trim().length === 0) {
      return { ok: false, reason: "command must be a non-empty string" };
    }
    if (command.length > MAX_COMMAND_CHARS) {
      return { ok: false, reason: `command exceeds ${MAX_COMMAND_CHARS} characters` };
    }
    if (!(await sandboxAvailable())) {
      return { ok: false, reason: `filesystem sandbox unavailable: ${bwrapPath} is not executable` };
    }
    if (!overlaid) return await runSandboxed(context, { command, cwd, timeoutMs, lane, overlaid });
    // Every overlay run mounts the round's one upper and work directory, and overlayfs lends them to one mount at a
    // time: a second mount resets the work directory under the first and breaks that run's writes. So a round's
    // overlay runs take turns, each after the one before has ended (its mount goes with its namespace), and each
    // sees all that the earlier ones wrote.
    const turn = (overlayTurns.get(context) ?? Promise.resolve()).then(() => runSandboxed(context, { command, cwd, timeoutMs, lane, overlaid }));
    overlayTurns.set(context, turn.then(() => {}, () => {}));
    return await turn;
  }

  /** One command in the sandbox, once exec has taken it: an overlay run in its round's turn. */
  async function runSandboxed(context, { command, cwd, timeoutMs, lane, overlaid }) {
    if (overlaid) {
      // A run that waited for its turn may find its round over: the round's layers are gone and not made again.
      if (active.get(context.reviewerSessionID) !== context) return { ok: false, reason: "workspace overlay unavailable: the round has ended" };
      const prepared = await prepareOverlay(context);
      if (!prepared.ok) return prepared;
      const written = await overlayWrites(context);
      if (written && written.bytes > effectiveLimits.overlayMaxBytes) {
        return { ok: false, reason: `the workspace overlay holds ${written.bytes} bytes written by earlier runs of this round, over its ${effectiveLimits.overlayMaxBytes}-byte limit: no further overlay run` };
      }
    }
    let absoluteCwd;
    // A command in the overlay starts in the workspace, like the checks it stands in for.
    if (lane === "investigation" || lane === "workspace" || overlaid) {
      if (cwd === "." || !cwd) {
        absoluteCwd = context.workspaceDir;
      } else if (path.isAbsolute(cwd)) {
        const canonical = path.resolve(cwd);
        if (canonical !== context.workspaceDir && !canonical.startsWith(context.workspaceDir + path.sep)) {
          return { ok: false, reason: "cwd escapes the audited workspace" };
        }
        absoluteCwd = canonical;
      } else {
        const resolved = path.resolve(context.workspaceDir, cwd);
        if (resolved !== context.workspaceDir && !resolved.startsWith(context.workspaceDir + path.sep)) {
          return { ok: false, reason: "cwd escapes the audited workspace" };
        }
        absoluteCwd = resolved;
      }
    } else {
      if (cwd !== ".") {
        const inner = resolveScratchPath(context.root, cwd);
        if (!inner.ok) return inner;
        const outer = await ensureParentChain(context.root, cwd);
        if (!outer.ok) return outer;
        const stats = await statOrNull(outer.path);
        if (stats && !stats.isDirectory()) return { ok: false, reason: `cwd '${cwd}' is not a directory` };
      }
      absoluteCwd = cwd === "." ? context.root : path.join(context.root, cwd);
    }

    const requestedTimeout = Number(timeoutMs);
    let effectiveTimeout = Number.isFinite(requestedTimeout) && requestedTimeout > 0
      ? Math.min(Math.floor(requestedTimeout), effectiveLimits.maxExecTimeoutMs)
      : effectiveLimits.execTimeoutMs;
    // The round's budget bounds the sum of its commands and its wall clock.
    if (context.meter) {
      const allowance = context.meter.execAllowance(effectiveTimeout);
      if (allowance < 1000) return { ok: false, reason: "this round's sandbox time is used: no further command runs. Conclude with what you have and list the rest under not_reviewed." };
      effectiveTimeout = Math.min(effectiveTimeout, Math.floor(allowance));
    }

    const before = await computeWorkspaceFingerprint(context.workspaceDir);
    const startedAt = now();
    const invocation = buildSandboxInvocation(context, { command, cwd: absoluteCwd, workspace: overlaid ? "overlay" : "ro" });

    const result = await new Promise((resolve) => {
      const child = spawn(invocation.binary, invocation.args, {
        cwd: context.root,
        detached: true,
        stdio: ["ignore", "pipe", "pipe"],
      });
      let stdout = "";
      let stderr = "";
      let spawnError = null;
      let timedOut = false;
      let timer = null;
      child.stdout.on("data", (chunk) => { stdout += chunk; });
      child.stderr.on("data", (chunk) => { stderr += chunk; });
      child.on("error", (error) => { spawnError = error; });
      if (effectiveTimeout > 0) {
        timer = setTimeout(() => {
          timedOut = true;
          try { process.kill(-child.pid, "SIGKILL"); } catch {}
        }, effectiveTimeout);
      }
      child.on("close", (code, signal) => {
        if (timer) clearTimeout(timer);
        resolve({ code, signal, stdout, stderr, spawnError, timedOut });
      });
    });

    const completedAt = now();
    if (context.meter) context.meter.ran(completedAt - startedAt);
    const after = await computeWorkspaceFingerprint(context.workspaceDir);
    const written = overlaid ? await overlayWrites(context) : null;
    const stdoutTail = outputTail(result.stdout, effectiveLimits.outputTailBytes);
    const stderrTail = outputTail(result.stderr, effectiveLimits.outputTailBytes);
    const observation = context.observationID ? workspaceObservationStatus(context.observationID) : null;
    const workspaceUnchanged = before.sha256 !== undefined && after.sha256 !== undefined
      ? before.sha256 === after.sha256 && (!observation || (observation.available && !observation.changed))
      : null;
    const receipt = {
      command,
      cwd: cwd === "." ? "." : cwd,
      lane,
      timeoutMs: effectiveTimeout,
      scratch: {
        round: context.round,
        reviewID: context.reviewID,
        reviewerSessionID: context.reviewerSessionID,
      },
      sandbox: {
        runtime: "bubblewrap",
        binary: invocation.binary,
        lane,
        workspaceMode: overlaid ? "overlay" : "ro",
        scratchMode: "rw",
        network: "unavailable",
        env: "cleared",
      },
      // What the round's overlay runs have written into the copy-on-write layer; the real tree holds none of it.
      ...(written ? { overlay: written } : {}),
      startedAt: nowIso(startedAt),
      completedAt: nowIso(completedAt),
      durationMs: completedAt - startedAt,
      exitCode: result.spawnError ? null : result.code,
      signal: result.signal ?? null,
      timedOut: result.timedOut,
      stdoutBytes: Buffer.byteLength(result.stdout),
      stderrBytes: Buffer.byteLength(result.stderr),
      stdoutSha256: sha256(result.stdout),
      stderrSha256: sha256(result.stderr),
      stdoutTail: stdoutTail.text,
      stderrTail: stderrTail.text,
      outputTruncated: stdoutTail.truncated || stderrTail.truncated,
      workspaceFingerprint: { before, after, unchanged: workspaceUnchanged,
        observation, coverage: observation ? "bounded change witness and endpoint hashes" : "endpoint comparison only" },
      error: result.spawnError ? String(result.spawnError.message ?? result.spawnError) : null,
    };
    if (log) {
      log("scratch.exec", {
        command: command.slice(0, 200),
        lane,
        exitCode: receipt.exitCode,
        timedOut: receipt.timedOut,
        workspaceUnchanged,
      });
    }
    return { ok: true, receipt };
  }

  async function execWorkspace(context, { command, cwd = ".", timeoutMs } = {}) {
    return await exec(context, { command, cwd, timeoutMs, lane: "investigation" });
  }

  /** Check receipts executed in the active round (host-generated, per-round). */
  function listChecks(reviewerSessionID) {
    const context = active.get(reviewerSessionID);
    if (!context || !Array.isArray(context.checks)) return [];
    return context.checks.map((receipt) => ({
      checkID: receipt.checkID,
      kind: receipt.kind,
      status: receipt.status,
      commandExitCode: receipt.commandExitCode,
      timedOut: receipt.timedOut,
      signal: receipt.signal,
      command: receipt.command,
      durationMs: receipt.durationMs,
      workspaceMode: receipt.sandbox?.workspaceMode ?? "ro",
      candidate: receipt.candidate ?? null,
    }));
  }

  return {
    base,
    limits: effectiveLimits,
    listChecks,
    beginRound,
    activeFor,
    endRound,
    sweepStale,
    writeFile,
    editFile,
    exec,
    execWorkspace,
    scratchUsage,
    sandboxAvailable,
    overlayAvailable,
    roundRootFor,
  };
}

/**
 * First-class mechanical check evidence (CheckReceipt).
 *
 * Trust boundary: the model supplies ONLY execution parameters (command,
 * kind, excerpt/cwd/timeout preferences). Every mechanical status field
 * (command_exit_code, timed_out, signal, status) is generated by the host
 * from the sandbox execution result object — never from stdout text.
 * Prose such as echo '{"status":"passed"}' can never become a receipt.
 */
export const CHECK_SCHEMA = "reviewer-check-receipt/v1";
export const CHECK_KINDS = Object.freeze(["test", "build", "lint", "typecheck", "diff", "generic"]);
export const CHECK_STATUSES = Object.freeze([
  "passed", "failed", "timed_out", "signalled", "wrapper_failure", "command_not_found",
  "identical", "different", "error",
]);

export function isCheckKind(value) {
  return typeof value === "string" && CHECK_KINDS.includes(value);
}

/**
 * Quote-aware scan for shell control operators at the top level of a
 * command (pipelines `|`, sequencing `;`, background/AND/OR `&`, and
 * command-separating newlines). Any of these lets the LAST executed stage
 * decide the wrapper exit code, so an authoritative check composed with
 * them could launder a failure into a passing receipt
 * (e.g. `failing_test | cat`, `failing_test; true`, `failing_test || true`).
 * Pipes inside quotes are literal arguments (grep -E 'a|b') and are allowed.
 */
export function hasTopLevelShellControl(command) {
  if (typeof command !== "string") return false;
  let quote = null;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      continue;
    }
    if (quote === '"') {
      if (ch === "\\") { i += 1; continue; }
      if (ch === '"') quote = null;
      continue;
    }
    if (ch === "\\") { i += 1; continue; }
    if (ch === "'" || ch === '"') { quote = ch; continue; }
    if (ch === "|" || ch === ";" || ch === "&" || ch === "\n" || ch === "\r") return true;
  }
  return false;
}

/** Parse a node --test TAP summary (diagnostic only; process status stays authoritative). */
export function parseTapSummary(text) {
  if (typeof text !== "string") return null;
  const get = (name) => {
    const m = text.match(new RegExp(`^#\\s*${name}\\s+(\\d+)\\s*$`, "m"));
    return m ? Number(m[1]) : null;
  };
  const tests = get("tests");
  if (tests === null) return null;
  return { tests, pass: get("pass"), fail: get("fail"), skipped: get("skipped"), cancelled: get("cancelled"), todo: get("todo") };
}

/**
 * Opaque receipt identity, cryptographically bound to the executed check.
 * Each execution gets a distinct ID (startedAt is part of the digest); no
 * weak sequential IDs are used so receipts stay unambiguous across
 * restart/review boundaries.
 */
export function computeCheckID(fields) {
  const canonical = JSON.stringify({
    kind: fields.kind ?? null,
    command: fields.command ?? null,
    cwd: fields.cwd ?? null,
    commandExitCode: fields.commandExitCode ?? null,
    shellWrapperExitCode: fields.shellWrapperExitCode ?? null,
    timedOut: Boolean(fields.timedOut),
    signal: fields.signal ?? null,
    startedAt: fields.startedAt ?? null,
    reviewID: fields.reviewID ?? null,
    round: fields.round ?? null,
    reviewerSessionID: fields.reviewerSessionID ?? null,
    workerSessionID: fields.workerSessionID ?? null,
  });
  return `chk_${sha256(canonical)}`;
}

/**
 * Map raw execution outcome to the check status taxonomy. `signal` here is
 * the sandbox wrapper signal; a 128+N wrapper exit without a signal is
 * marked unknown_or_inferred (never fabricated) and stays non-success.
 */
export function mapCheckStatus({ kind, commandExitCode, timedOut, signal, error, stderrTail }) {
  if (timedOut) return { status: "timed_out", signal: signal ?? null };
  if (signal) return { status: "signalled", signal };
  if (error || commandExitCode === null || commandExitCode === undefined) {
    return { status: "wrapper_failure", signal: null };
  }
  const errText = typeof stderrTail === "string" ? stderrTail : "";
  if (commandExitCode === 127 && /command not found|cannot execute|No such file/i.test(errText)) {
    return { status: "command_not_found", signal: null };
  }
  if (kind === "diff") {
    if (commandExitCode === 0) return { status: "identical", signal: null };
    if (commandExitCode === 1) return { status: "different", signal: null };
    return { status: "error", signal: null };
  }
  if (commandExitCode === 0) {
    return { status: "passed", signal: null };
  }
  if (commandExitCode > 128 && commandExitCode < 128 + 64) {
    return { status: "failed", signal: "unknown_or_inferred" };
  }
  return { status: "failed", signal: null };
}

/**
 * A receipt is historically valid for what was checked, but stale for a new
 * candidate when the workspace fingerprint moved. Compare against the
 * existing Reviewer workspace-fingerprint model (no second binding model).
 */
export function isCheckStale(receipt, currentFingerprint) {
  const after = receipt?.candidate?.workspaceAfter ?? null;
  if (typeof after !== "string" || after.length === 0) return true;
  if (typeof currentFingerprint !== "string" || currentFingerprint.length === 0) return true;
  return after !== currentFingerprint;
}

/**
 * Future Trace Phase F bridge (interface only; no Trace dependency).
 * A CheckReceipt maps naturally to a typed mechanical claim without any
 * change to Trace V2-A core:
 *
 *   CheckReceipt { kind: "test", status: "passed", checkID }
 *     -> claim { type: "test_command_completed",
 *                status: "VERIFIED_MECHANICAL",
 *                evidence: [checkID] }
 */
export const CHECK_RECEIPT_PHASE_F_HINT = Object.freeze({
  claimType: "test_command_completed",
  claimStatus: "VERIFIED_MECHANICAL",
  evidenceField: "checkID",
});

/**
 * Execute an authoritative mechanical check inside the existing Reviewer
 * scratch sandbox and return a host-generated CheckReceipt. Same sandbox,
 * same read-only workspace, same quotas/timeouts as review_scratch_exec —
 * no broader execution capability.
 *
 * The host owns exit-code capture (logfile pattern via
 * buildSafeReviewCommand); the model-supplied command is never trusted to
 * capture its own status. Status-masking pipelines are rejected for
 * authoritative checks: filtering is already handled by the tool.
 */
export async function runStructuredCheck(manager, context, { command, kind = "generic", timeoutMs, excerptLines = 30, cwd = ".", lane = "scratch", workspace = "ro" } = {}) {
  if (!manager || typeof manager.exec !== "function") throw new TypeError("runStructuredCheck requires a scratch manager");
  if (!context) throw new TypeError("runStructuredCheck requires an active round context");
  if (typeof command !== "string" || command.trim().length === 0) {
    return { ok: false, reason: "command must be a non-empty string" };
  }
  if (!isCheckKind(kind)) {
    return { ok: false, reason: `unknown check kind ${JSON.stringify(kind)}; expected one of ${CHECK_KINDS.join(", ")}` };
  }
  // Same classifier, sensitive-path and denylist protections as the
  // reviewer shell path: review_check is never more capable than exec.
  let gate = null;
  try {
    gate = checkReviewerTool("shell", { command });
  } catch (error) {
    return { ok: false, reason: `reviewer command gate unavailable: ${error?.message ?? error}` };
  }
  if (!gate.allowed) {
    return { ok: false, reason: `reviewer command refused (${gate.code ?? "denied"}): ${gate.reason}`, code: gate.code ?? null, route: gate.route ?? null };
  }
  // Authoritative checks must be a SINGLE direct command: pipelines,
  // sequencing, backgrounding or newlines would let the last stage decide
  // the wrapper exit code (failing_test | cat; failing_test; true;
  // failing_test || true), laundering a failure into a passing receipt.
  // The tool owns output filtering (excerptLines); review_scratch_exec
  // remains available for exploratory pipelines.
  if (hasTopLevelShellControl(command)) {
    return {
      ok: false,
      reason: "review_check requires a single direct command (no |, ;, &, or newline chaining): the last stage of a compound command would decide the exit status; output filtering is already handled by the tool (use review_scratch_exec for exploratory pipelines)",
      code: "SHELL_CONTROL_NOT_ALLOWED",
    };
  }
  // Defense in depth: the known-filter detector stays behind the grammar
  // gate for any position the quote-aware scan may not cover.
  if (isStatusMaskingPipeline(command)) {
    return {
      ok: false,
      reason: "status-masking pipeline rejected for review_check: run the authoritative check directly; output filtering is already handled by the tool (use review_scratch_exec for exploratory pipelines)",
      code: "STATUS_MASKING_PIPELINE",
    };
  }
  const safe = buildSafeReviewCommand(command, { excerptLines });
  const res = await manager.exec(context, { command: safe, cwd, timeoutMs, lane, workspace });
  if (!res.ok) return { ok: false, reason: res.reason ?? "exec refused", command };
  const r = res.receipt;
  const commandExitCode = r.exitCode;
  const mapped = mapCheckStatus({
    kind,
    commandExitCode,
    timedOut: r.timedOut,
    signal: r.signal ?? null,
    error: r.error ?? null,
    stderrTail: r.stderrTail ?? "",
  });
  const checkID = computeCheckID({
    kind, command, cwd,
    commandExitCode, shellWrapperExitCode: r.exitCode,
    timedOut: r.timedOut, signal: mapped.signal,
    startedAt: r.startedAt,
    reviewID: context.reviewID ?? null, round: context.round ?? null,
    reviewerSessionID: context.reviewerSessionID ?? null,
    workerSessionID: context.workerSessionID ?? null,
  });
  // Raw output preservation: full stdout/stderr saved as scratch evidence
  // (best effort under existing quotas); the model-visible result stays
  // bounded while exact bytes remain retrievable with their hashes.
  let outputRefs = { stdout: null, stderr: null };
  if (manager.writeFile && typeof r.stdoutTail === "string") {
    try {
      // NOTE: exec receipt keeps only a bounded tail; full streams are not
      // retained by the sandbox transport, so refs point at the preserved
      // bounded evidence plus its hash. See receipt.outputNote.
      const w1 = await manager.writeFile(context, `checks/${checkID}.stdout.log`, r.stdoutTail);
      const w2 = await manager.writeFile(context, `checks/${checkID}.stderr.log`, r.stderrTail ?? "");
      if (w1.ok) outputRefs.stdout = { path: `checks/${checkID}.stdout.log`, bytes: w1.bytes, sha256: w1.sha256 };
      if (w2.ok) outputRefs.stderr = { path: `checks/${checkID}.stderr.log`, bytes: w2.bytes, sha256: w2.sha256 };
    } catch {
      // Preservation failure never invalidates the mechanical status.
    }
  }
  const receipt = {
    schema: CHECK_SCHEMA,
    checkID,
    kind,
    command,
    cwd: r.cwd ?? cwd,
    lane,
    startedAt: r.startedAt ?? null,
    finishedAt: r.completedAt ?? null,
    durationMs: r.durationMs ?? null,
    commandExitCode,
    shellWrapperExitCode: r.exitCode,
    timedOut: Boolean(r.timedOut),
    signal: mapped.signal,
    status: mapped.status,
    diagnostics: kind === "test" ? parseTapSummary(r.stdoutTail ?? "") : null,
    diagnosticsNote: "diagnostic only; authoritative status is the process exit code",
    excerpt: { stdoutTail: r.stdoutTail ?? "", stderrTail: r.stderrTail ?? "", truncated: Boolean(r.outputTruncated) },
    outputRefs,
    outputNote: "sandbox transport preserves a bounded tail; refs carry its sha256 for integrity",
    sandbox: r.sandbox ?? null,
    ...(r.overlay ? { overlay: r.overlay } : {}),
    candidate: {
      reviewID: context.reviewID ?? null,
      round: context.round ?? null,
      workerSessionID: context.workerSessionID ?? null,
      reviewerSessionID: context.reviewerSessionID ?? null,
      workspaceBefore: r.workspaceFingerprint?.before?.sha256 ?? null,
      workspaceAfter: r.workspaceFingerprint?.after?.sha256 ?? null,
      workspaceUnchanged: r.workspaceFingerprint?.unchanged ?? null,
      observation: r.workspaceFingerprint?.observation ?? null,
    },
    traceRefs: null,
    phaseF: CHECK_RECEIPT_PHASE_F_HINT,
  };
  if (Array.isArray(context.checks)) context.checks.push(receipt);
  return { ok: true, receipt };
}

function toolResult(title, content, metadata) {
  return { title, content, metadata };
}

/** What the round's overlay runs wrote, as one line of a result. */
function overlayLine(written) {
  const sample = written.sample?.length ? `: ${written.sample.slice(0, 8).join(", ")}${written.files + written.deleted > 8 ? ", …" : ""}` : "";
  return `overlay so far: ${written.files} file(s) written, ${written.deleted} deleted, ${written.bytes} bytes${written.partial ? " (count stopped early)" : ""}${sample}`;
}

/**
 * The three reviewer-only scratch tools. Every tool re-checks that the caller
 * is a bound reviewer session and resolves the ACTIVE round from
 * host-provided identity — never from model args.
 */
export function createReviewScratchTools({ manager, isReviewerSession, logger } = {}) {
  if (!manager || typeof manager.activeFor !== "function") throw new TypeError("scratch tools require a scratch manager");
  if (typeof isReviewerSession !== "function") throw new TypeError("scratch tools require isReviewerSession()");
  const log = typeof logger === "function" ? logger : null;

  function callingSessionID(context) {
    const c = isPlainObject(context) ? context : {};
    return (
      firstString(c, ["sessionID", "sessionId", "session_id"]) ??
      firstString(c.session, ["id", "sessionID"])
    );
  }

  function activeContext(context) {
    const caller = callingSessionID(context);
    if (typeof caller !== "string" || !isReviewerSession(caller)) {
      return { refused: "review_scratch_* tools are available only to the bound reviewer session." };
    }
    const active = manager.activeFor(caller);
    if (!active) {
      return { refused: "no active review round: scratch is created per review round and removed when the round completes." };
    }
    return { caller, active };
  }

  function formatRefusal(title, refused) {
    return toolResult(title, refused, { error: "refused", reason: refused });
  }

  function receiptMetadata(receipt) {
    return {
      scratch: receipt?.scratch ?? null,
      sandbox: receipt?.sandbox ?? null,
      startedAt: receipt?.startedAt ?? null,
      completedAt: receipt?.completedAt ?? null,
      durationMs: receipt?.durationMs ?? null,
      exitCode: receipt?.exitCode ?? null,
      timedOut: receipt?.timedOut ?? false,
      stdoutBytes: receipt?.stdoutBytes ?? null,
      stderrBytes: receipt?.stderrBytes ?? null,
      stdoutSha256: receipt?.stdoutSha256 ?? null,
      stderrSha256: receipt?.stderrSha256 ?? null,
      outputTruncated: receipt?.outputTruncated ?? false,
      workspaceFingerprint: receipt?.workspaceFingerprint ?? null,
    };
  }

  const write = {
    name: REVIEW_SCRATCH_WRITE_TOOL,
    description:
      "Write one UTF-8 file in the disposable per-round review scratch (the ONLY writable area; the audited workspace is read-only). " +
      "The path is scratch-relative (for example probe.js or fixtures/input.json); absolute paths and '..' are rejected. " +
      "Files written here are available relative to the review_scratch_exec default working directory (cwd '.' = the same scratch root).",
    args: {
      path: { type: "string", description: "Scratch-relative file path", optional: false },
      content: { type: "string", description: "Full UTF-8 file content", optional: false },
    },
    input: {
      type: "object",
      properties: { path: { type: "string" }, content: { type: "string" } },
      required: ["path", "content"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const state = activeContext(context);
      if (state.refused) return formatRefusal(REVIEW_SCRATCH_WRITE_TOOL, state.refused);
      const result = await manager.writeFile(state.active, args.path, args.content);
      if (!result.ok) return formatRefusal(REVIEW_SCRATCH_WRITE_TOOL, `scratch write refused: ${result.reason}`);
      if (log) log("scratch.write", { path: result.path, bytes: result.bytes });
      return toolResult(
        REVIEW_SCRATCH_WRITE_TOOL,
        `Wrote ${result.path} (${result.bytes} bytes, sha256 ${result.sha256.slice(0, 16)}) to the review scratch for round ${state.active.round}.`,
        {
          path: result.path,
          bytes: result.bytes,
          sha256: result.sha256,
          scratch: { root: state.active.root, round: state.active.round, reviewID: state.active.reviewID },
        },
      );
    },
  };

  const edit = {
    name: REVIEW_SCRATCH_EDIT_TOOL,
    description:
      "Exact-string edit of one file in the disposable per-round review scratch. Fails when oldString is missing or ambiguous; " +
      "set replaceAll to replace every occurrence. The audited workspace is never editable.",
    args: {
      path: { type: "string", description: "Scratch-relative file path", optional: false },
      oldString: { type: "string", description: "Exact text to replace", optional: false },
      newString: { type: "string", description: "Replacement text", optional: false },
      replaceAll: { type: "boolean", description: "Replace every occurrence (default false)", optional: true },
    },
    input: {
      type: "object",
      properties: {
        path: { type: "string" },
        oldString: { type: "string" },
        newString: { type: "string" },
        replaceAll: { type: "boolean" },
      },
      required: ["path", "oldString", "newString"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const state = activeContext(context);
      if (state.refused) return formatRefusal(REVIEW_SCRATCH_EDIT_TOOL, state.refused);
      const result = await manager.editFile(state.active, args.path, args.oldString, args.newString, args.replaceAll === true);
      if (!result.ok) return formatRefusal(REVIEW_SCRATCH_EDIT_TOOL, `scratch edit refused: ${result.reason}`);
      return toolResult(
        REVIEW_SCRATCH_EDIT_TOOL,
        `Edited ${result.path} (${result.replacements} replacement(s), ${result.bytes} bytes) in the review scratch for round ${state.active.round}.`,
        {
          path: result.path,
          replacements: result.replacements,
          bytes: result.bytes,
          sha256: result.sha256,
          scratch: { root: state.active.root, round: state.active.round, reviewID: state.active.reviewID },
        },
      );
    },
  };

  const exec = {
    name: REVIEW_SCRATCH_EXEC_TOOL,
    description:
      "Run a shell command inside a Bubblewrap filesystem sandbox (/bin/bash WITHOUT pipefail): the audited workspace is mounted read-only, only the per-round review scratch is writable, " +
      "the host runtime is read-only, the environment is cleared and network is unavailable. Use it for probes, fixtures, compilers, tests and reproductions. " +
      "Writes to the audited workspace fail with EROFS by design. " +
      "Default working directory (cwd '.') is the same scratch root used by review_scratch_write. " +
      "workspace:'overlay' runs the command in a copy-on-write view of the workspace instead: it starts in the workspace directory (cwd is then relative to it), may write into the tree, and nothing it writes reaches the real files; what the round's overlay runs wrote is kept until the round ends and summarized in the result. " +
      "Evidence rule: a pipeline such as cmd1 | head/tail/grep/tee reports the LAST command status, not cmd1. " +
      "When a command success is review evidence, run the authoritative command directly to a log file, capture rc=$? immediately, filter the saved log only afterward (tail/grep ... || true), and exit \"$rc\".",
    args: {
      command: { type: "string", description: "Shell command to run in the sandbox", optional: false },
      cwd: { type: "string", description: "Relative to this round's scratch root. Omit or use '.'. Never pass the absolute workspace path. To test workspace files, keep cwd='.' and use their absolute paths inside command (the workspace is mounted read-only). With workspace:'overlay' cwd is relative to the workspace instead, and '.' is the workspace directory.", optional: true },
      timeoutMs: { type: "number", description: `Timeout in ms (default ${DEFAULT_LIMITS.execTimeoutMs}, max ${DEFAULT_LIMITS.maxExecTimeoutMs}; the round's remaining command time may be less)`, optional: true },
      workspace: { type: "string", description: "'ro' (default): the workspace is read-only. 'overlay': a copy-on-write view of it, for commands that write into the tree.", optional: true },
    },
    input: {
      type: "object",
      properties: {
        command: { type: "string" },
        cwd: { type: "string" },
        timeoutMs: { type: "number" },
        workspace: { type: "string", enum: [...WORKSPACE_MODES] },
      },
      required: ["command"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const state = activeContext(context);
      if (state.refused) return formatRefusal(REVIEW_SCRATCH_EXEC_TOOL, state.refused);
      const result = await manager.exec(state.active, {
        command: args.command,
        cwd: typeof args.cwd === "string" && args.cwd.length > 0 ? args.cwd : ".",
        timeoutMs: args.timeoutMs,
        workspace: args.workspace === "overlay" ? "overlay" : "ro",
      });
      if (!result.ok) return formatRefusal(REVIEW_SCRATCH_EXEC_TOOL, `scratch exec refused: ${result.reason}`);
      const receipt = result.receipt;
      const lines = [
        `$ ${receipt.command}`,
        `exit code: ${receipt.exitCode ?? "(none)"}${receipt.signal ? ` signal ${receipt.signal}` : ""}${receipt.timedOut ? " (timed out)" : ""} in ${(receipt.durationMs / 1000).toFixed(2)}s`,
        `sandbox: workspace ${receipt.sandbox.workspaceMode === "overlay" ? "overlay (copy-on-write: the real files are untouched)" : "ro"}, scratch rw, network unavailable, round ${receipt.scratch.round}`,
      ];
      if (receipt.overlay) lines.push(overlayLine(receipt.overlay));
      if (receipt.error) lines.push(`spawn error: ${receipt.error}`);
      if (receipt.stdoutTail) lines.push("--- stdout ---", receipt.stdoutTail);
      if (receipt.stderrTail) lines.push("--- stderr ---", receipt.stderrTail);
      if (receipt.outputTruncated) lines.push("(output truncated; bounded tail shown, sha256 recorded in metadata)");
      lines.push(
        receipt.workspaceFingerprint?.unchanged === true
          ? "workspace fingerprint unchanged before/after"
          : "workspace fingerprint comparison unavailable or changed; inspect metadata",
      );
      return toolResult(REVIEW_SCRATCH_EXEC_TOOL, lines.join("\n"), receiptMetadata(receipt));
    },
  };

  const check = {
    name: REVIEW_CHECK_TOOL,
    description:
      "Bound Reviewer sessions only; the main worker runs its tests with the native shell tool. Run one authoritative mechanical check (test/build/lint/typecheck/diff/generic) in the same Bubblewrap sandbox as review_scratch_exec and return a host-generated structured CheckReceipt. " +
      "Prefer this over review_scratch_exec whenever a command success is review evidence (tests passed, build succeeded, diff identical, lint clean, typecheck passed). " +
      "The host owns exit-code capture and filtering; the command must be a single direct command (no |, ;, &, or newline chaining) so the authoritative process status cannot be masked. " +
      "Use review_scratch_exec for exploratory shell work, inspection, grep, pipelines and diagnostics. " +
      "Files written by review_scratch_write are available relative to the default working directory (cwd '.' = the same scratch root). " +
      "workspace:'overlay' runs the check in a copy-on-write view of the workspace, starting in the workspace directory: use it for the project's own test suite, build or typecheck when they write into the tree. Nothing the check writes reaches the real files. " +
      "The receipt's id is what confirms a test, build, lint or typecheck claim: cite it in the claim's evidence.",
    args: {
      command: { type: "string", description: "Authoritative check as a single direct command; |, ;, &, and newline chaining are rejected (output filtering is handled by the tool)", optional: false },
      kind: { type: "string", description: "Check kind: test, build, lint, typecheck, diff, generic (default generic)", optional: true },
      cwd: { type: "string", description: "Relative to this round's scratch root. Omit or use '.'. Never pass the absolute workspace path. To test workspace files, keep cwd='.' and use their absolute paths inside command (the workspace is mounted read-only). With workspace:'overlay' cwd is relative to the workspace instead, and '.' is the workspace directory.", optional: true },
      timeoutMs: { type: "number", description: `Timeout in ms (default ${DEFAULT_LIMITS.execTimeoutMs}, max ${DEFAULT_LIMITS.maxExecTimeoutMs}; the round's remaining command time may be less)`, optional: true },
      excerptLines: { type: "number", description: "Bounded excerpt lines from saved output (default 30)", optional: true },
      workspace: { type: "string", description: "'ro' (default): the workspace is read-only. 'overlay': a copy-on-write view of it, for checks that write into the tree.", optional: true },
    },
    input: {
      type: "object",
      properties: {
        command: { type: "string" },
        kind: { type: "string" },
        cwd: { type: "string" },
        timeoutMs: { type: "number" },
        excerptLines: { type: "number" },
        workspace: { type: "string", enum: [...WORKSPACE_MODES] },
      },
      required: ["command"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const state = activeContext(context);
      if (state.refused) return formatRefusal(REVIEW_CHECK_TOOL, state.refused);
      const result = await runStructuredCheck(manager, state.active, {
        command: args.command,
        kind: typeof args.kind === "string" && args.kind.length > 0 ? args.kind : "generic",
        cwd: typeof args.cwd === "string" && args.cwd.length > 0 ? args.cwd : ".",
        timeoutMs: args.timeoutMs,
        excerptLines: Number.isSafeInteger(args.excerptLines) && args.excerptLines > 0 ? args.excerptLines : 30,
        workspace: args.workspace === "overlay" ? "overlay" : "ro",
      });
      if (!result.ok) return formatRefusal(REVIEW_CHECK_TOOL, `review check refused: ${result.reason}`);
      const r = result.receipt;
      r.hostSource = { reviewerSessionID: state.active.reviewerSessionID,
        messageID: firstString(context ?? {}, ["messageID", "messageId"]),
        callID: firstString(context ?? {}, ["callID", "callId"]),
        recovery: "canonical Reviewer tool result via review_context_search/review_context_expand; scratch output paths expire at round end" };
      const lines = [
        "CHECK RESULT",
        `id: ${r.checkID}`,
        `kind: ${r.kind}`,
        `status: ${r.status}`,
        `command_exit_code: ${r.commandExitCode ?? "(none)"}`,
        `timed_out: ${r.timedOut}`,
        `signal: ${r.signal ?? "none"}`,
        `duration: ${((r.durationMs ?? 0) / 1000).toFixed(2)}s`,
        `candidate: review ${r.candidate.reviewID ?? "?"} round ${r.candidate.round ?? "?"}`,
        `workspace: ${r.sandbox?.workspaceMode === "overlay" ? "overlay (copy-on-write: the real files are untouched)" : "read-only"}`,
      ];
      if (r.overlay) lines.push(overlayLine(r.overlay));
      if (r.diagnostics && typeof r.diagnostics.tests === "number") {
        lines.push(`tests: ${r.diagnostics.tests} pass=${r.diagnostics.pass ?? "?"} fail=${r.diagnostics.fail ?? "?"} skipped=${r.diagnostics.skipped ?? "?"}`);
      }
      if (r.outputRefs?.stdout) lines.push(`output_ref (round-lifetime scratch): ${r.outputRefs.stdout.path} (sha256 ${r.outputRefs.stdout.sha256.slice(0, 16)})`);
      if (r.excerpt?.stdoutTail) lines.push("--- excerpt (stdout tail) ---", r.excerpt.stdoutTail);
      if (r.excerpt?.stderrTail) lines.push("--- excerpt (stderr tail) ---", r.excerpt.stderrTail);
      if (r.excerpt?.truncated) lines.push("(output truncated; bounded excerpt shown, hashes recorded in metadata)");
      lines.push("mechanical status above is host-measured; prose interpretation remains the reviewer's judgment");
      return toolResult(REVIEW_CHECK_TOOL, lines.join("\n"), { receipt: r });
    },
  };

  return { write, edit, exec, check };
}
