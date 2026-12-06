// Reviewer visual perception on the host (REV-3, approved 2026-10-18).
//
// The visual plugin runs its CLI through the native shell under the calling tool's context
// (visual src/index.js execute(): `[/usr/bin/env K=V ...] '<node>' '<cli.js>' --request '<json>'`). For a
// reviewer session the inline reviewer replaces that shell with the Bubblewrap investigation sandbox (no
// network, no display, throwaway HOME), so a gate-admitted visual_observe could never render a URL, capture a
// window or deliver its image. This module decides whether one such shell call may run on the host instead.
//
// Provenance is the call ID, which a model cannot forge: the gateway records the ID of each visual_* call it
// admitted, and only code running inside that tool execution holds a context carrying it. A reviewer-typed
// shell call has its own ID and keeps today's sandbox path. The command checks below are defence in depth:
// argv, node, cli and environment come from the reviewer's `visualPlugin` option filled in at deploy, never
// from model input; the request can neither redirect the store, enable features, start a job, nor change the
// source the gate admitted; and no file under a secret path is read on the host.
//
// What this widens (deploy note): an admitted, non-acting capture runs as the reviewer session on the host, with
// network and display. A URL would render in a fresh isolated browser that has none of the worker's cookies or tab
// state, so what it may open is the reviewer tool policy's decision (permissions.js urlAllowed): no URL at all
// unless a network group is on, and never a loopback or private address (the OpenCode API on :29374, engmem on
// :18971) unless the operator listed that origin. That holds for every visual tool and every selector a call names.
// The host name is resolved here as well, once the policy allows the URL (no lookup without a network group): a
// public name that answers with a private address is refused. A redirect the page itself follows is the visual
// runtime's to stop, not this gate's. A desktop window may only be watched (scenario 'wait'); scroll/set/activate
// steps act on the operator's window and stay denied. Captures are written to the visual store, never into the
// audited workspace (request.root is pinned).
import fs from "node:fs/promises";
import dns from "node:dns/promises";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { checkReviewerTool, createReviewerToolPolicy, isPrivateHost, isSensitivePath, visualSourceSelectors } from "./permissions.js";
import { SECRET_MASK_RELATIVE } from "./review-scratch.js";

const require = createRequire(import.meta.url);
const sh = require("./vendor/mvdan-sh.cjs");

/** Reviewer perception tools whose internal visual CLI call may run on the host once admitted. */
export const VISUAL_PERCEPTION_TOOLS = Object.freeze(["visual_observe", "visual_evidence", "visual_inspect", "visual_compare", "visual_listen", "visual_measure", "visual_job"]);

// What each admitted tool's own execution sends to the CLI (visual src/index.js). visual_inspect review:true
// observes a file/URL first (VIS-1), then prepares and commits a review of that timeline.
const OPERATIONS = Object.freeze({
  visual_observe: new Set(["observe"]),
  visual_evidence: new Set(["evidence"]),
  visual_compare: new Set(["compare"]),
  // visual_listen decodes a local file's audio (2026-10-18): the same path checks as an observed file.
  visual_listen: new Set(["listen"]),
  visual_inspect: new Set(["inspect", "observe", "review_prepare", "review_commit"]),
  // visual 0.1.3+: ffprobe/ffmpeg measurement of a local file, and a job's status or the store's health
  visual_measure: new Set(["measure"]),
  visual_job: new Set(["job", "health"]),
});
// `vision` is the viewing model's picture limits, which the plugin reads from the host's catalog (visual 0.1.4).
const REQUEST_KEYS = new Set(["operation", "input", "owner", "features", "root", "budget", "vision"]);
// Keys that would name a new source or job in a review step: review steps reference only a timeline.
const REVIEW_FORBIDDEN_KEYS = ["source", "path", "url", "window", "scenario", "job_id", "before_id", "after_id"];
// Same allowlist as the visual plugin's environment override (desktop session variables only).
const ALLOWED_ENVIRONMENT = new Set(["DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
  "AT_SPI_BUS_ADDRESS", "XDG_SESSION_TYPE", "GTK_A11Y", "NO_AT_BRIDGE"]);
// With no policy passed, what the reviewer tool gate itself applies: no network group, no listed origin.
const DEFAULT_POLICY = createReviewerToolPolicy();

const isPlainObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

/**
 * The deploy-time `visualPlugin` option: {cli, node, environment?, features, storeRoot?, budget?, runtimeLauncher?},
 * mirroring the visual plugin's own options (its `node`, and its `runtimeLauncher` when it has one, must be the
 * same values: the command the visual plugin builds is compared word for word). Returns null (pass-through off:
 * every reviewer shell call stays in the sandbox, as before) unless cli and node are absolute paths and the rest is
 * well formed.
 */
export function normalizeVisualPluginConfig(raw) {
  if (!isPlainObject(raw)) return null;
  const { cli, node, environment = {}, features = {}, storeRoot, budget, runtimeLauncher = [] } = raw;
  if (typeof cli !== "string" || !path.isAbsolute(cli)) return null;
  if (typeof node !== "string" || !path.isAbsolute(node)) return null;
  if (!isPlainObject(environment) || !isPlainObject(features)) return null;
  for (const [key, value] of Object.entries(environment))
    if (!ALLOWED_ENVIRONMENT.has(key) || typeof value !== "string" || value.length > 2000) return null;
  if (storeRoot !== undefined && (typeof storeRoot !== "string" || storeRoot.length === 0)) return null;
  if (budget !== undefined && !isPlainObject(budget)) return null;
  // The same bounds the visual plugin puts on its trusted launcher prefix (visual src/index.js execute()).
  if (!Array.isArray(runtimeLauncher) || runtimeLauncher.length > 12 || runtimeLauncher.some((word) => typeof word !== "string" || !word || word.length > 4096)) return null;
  return Object.freeze({ cli, node, environment: Object.entries(environment), features, storeRoot, budget, runtimeLauncher: Object.freeze([...runtimeLauncher]) });
}

/** The fixed argv before the request JSON, exactly as the visual plugin builds it: [env] [launcher] node cli --request. */
export function expectedArgvPrefix(config) {
  const env = config.environment.length ? ["/usr/bin/env", ...config.environment.map(([key, value]) => `${key}=${value}`)] : [];
  return [...env, ...(config.runtimeLauncher ?? []), config.node, config.cli, "--request"];
}

// One word made only of literal text and single-quoted strings; anything that expands, substitutes or globs
// (unquoted *?[]{}~$, double quotes, $'..', command substitution) is refused.
function plainWord(word) {
  let out = "";
  for (const part of word?.Parts ?? []) {
    const type = sh.syntax.NodeType(part);
    if (type === "SglQuoted" && !part.Dollar) out += part.Value;
    else if (type === "Lit") {
      const text = part.Value.replaceAll("\\'", "'");
      if (!/^[A-Za-z0-9_\-.,/:=+@%']*$/.test(text)) return null;
      out += text;
    } else return null;
  }
  return out;
}

/** argv of a single simple command with no redirects, assignments, pipes or background; else null. */
export function parseExactArgv(command) {
  if (typeof command !== "string" || command.length === 0) return null;
  let file;
  try {
    file = sh.syntax.NewParser(sh.syntax.Variant(sh.syntax.LangBash)).Parse(command, "visual.sh");
  } catch {
    return null;
  }
  if (file.Stmts?.length !== 1) return null;
  const stmt = file.Stmts[0];
  if (stmt.Negated || stmt.Background || stmt.Coprocess || stmt.Redirs?.length) return null;
  if (sh.syntax.NodeType(stmt.Cmd) !== "CallExpr" || stmt.Cmd.Assigns?.length) return null;
  const argv = (stmt.Cmd.Args ?? []).map(plainWord);
  return argv.length && argv.every((word) => typeof word === "string") ? argv : null;
}

const canonical = (value) => JSON.stringify(value, (_key, item) =>
  isPlainObject(item) ? Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]])) : item);
const same = (left, right) => canonical(left) === canonical(right);
const pick = (value, keys) => Object.fromEntries(keys.filter((key) => value?.[key]).map((key) => [key, value[key]]));

/** True when a host path is a credential path or lies under a path the investigation sandbox masks. */
export function isSecretHostPath(file) {
  if (isSensitivePath(file)) return true;
  const home = os.homedir();
  return SECRET_MASK_RELATIVE.some((relative) => {
    const masked = path.join(home, relative);
    return file === masked || file.startsWith(`${masked}${path.sep}`);
  });
}

// Every selector the request names is checked, not only the one an observe opens first: visual_listen reads
// path ?? source and visual_measure path, and a window beside a source does not stop the CLI reading it.
async function secretSource(input, workdir) {
  for (const { raw, resolved, desktop } of visualSourceSelectors(input)) {
    if (typeof resolved !== "string") {
      if (desktop) continue;
      return "the source could not be resolved for a path check";
    }
    if (/^https?:\/\//i.test(resolved)) continue;
    // The CLI resolves the selector against its working directory without tilde expansion; a home-relative
    // reading is checked as well, so neither interpretation reaches a secret. visual_listen and visual_measure take
    // the text as given, without reading a JSON selector out of it, so that reading is checked too.
    const readings = [...new Set([resolved, ...(typeof raw === "string" ? [raw] : [])])];
    const candidates = readings.map((reading) => [reading, path.resolve(workdir, reading)]);
    if (resolved === "~" || resolved.startsWith("~/")) candidates.push([resolved, path.join(os.homedir(), resolved.slice(1))]);
    for (const [reading, absolute] of candidates) {
      const real = await fs.realpath(absolute).catch(() => absolute);
      if (isSecretHostPath(absolute) || isSecretHostPath(real)) return `the source '${reading}' is a secret-bearing path`;
    }
  }
  return null;
}

function inputMatches(entry, operation, input) {
  const args = entry.args ?? {};
  if (operation === "review_prepare" || operation === "review_commit") {
    if (entry.tool !== "visual_inspect" || args.review !== true) return "review steps need an admitted visual_inspect review:true";
    if (!isPlainObject(input)) return "the review input is not an object";
    const forbidden = REVIEW_FORBIDDEN_KEYS.filter((key) => input[key] !== undefined);
    if (forbidden.length) return `review steps may reference only a timeline (found ${forbidden.join(", ")})`;
    const timelines = [args.timeline_id, entry.observed].filter((id) => typeof id === "string");
    return timelines.includes(input.timeline_id) ? null : "the review references a timeline this call neither named nor observed";
  }
  if (entry.tool === "visual_inspect" && operation === "observe") {
    if (args.review !== true || args.timeline_id) return "observe-first runs only for visual_inspect review:true without a timeline";
    return same(input, pick(args, ["source", "path", "url"])) ? null : "the observed source differs from the admitted call";
  }
  // A job's state is read by its id; the store's health takes nothing.
  if (entry.tool === "visual_job") {
    if (operation === "job") return args.action === "status" && same(input, { job_id: args.job_id }) ? null : "the job request differs from the admitted status call";
    return args.action === "health" && same(input, {}) ? null : "the health request differs from the admitted call";
  }
  if (same(input, args)) return null;
  // The plugin turns off image delivery for a model without image input (visual src/index.js imageCapable).
  if (operation === "evidence" && args.include_image === true && same(input, { ...args, include_image: false })) return null;
  return "the request input differs from the admitted call";
}

/**
 * Whether the shell call's context carries the plugin's observe-class override for this operation. The visual
 * plugin (src/index.js execute()) sets {action:'visual_runtime', resources:['<operation>:observe:<kind>']} only
 * when its own classifyRequest finds the request observe-class; an act-class or invalid request goes out without
 * it, and then the host shell is not used even when the gate admitted the tool call.
 */
function observeClassPermission(permission, operation) {
  if (!isPlainObject(permission) || permission.action !== "visual_runtime") return false;
  const resources = permission.resources;
  if (!Array.isArray(resources) || resources.length !== 1 || typeof resources[0] !== "string") return false;
  const prefix = `${operation}:observe:`;
  return resources[0].startsWith(prefix) && /^[a-z][a-z_-]*$/.test(resources[0].slice(prefix.length));
}

/**
 * Decide whether the shell call made inside an admitted visual_* execution may run on the host.
 * `permission` is the shell call's context.permission (the visual plugin's visual_runtime override).
 * @returns {Promise<{ok: true, request: object} | {ok: false, reason: string}>}
 */
export async function admitVisualCommand({ entry, sessionID, input, config, directory, permission, policy, resolve = (host) => dns.lookup(host, { all: true }) }) {
  const deny = (reason) => ({ ok: false, reason });
  if (!entry || !config) return deny("no admitted visual call");
  if (input?.background || input?.supervisor !== undefined) return deny("background visual jobs are not admitted");
  const argv = parseExactArgv(input?.command);
  if (!argv) return deny("the command is not one plain visual CLI invocation");
  const prefix = expectedArgvPrefix(config);
  if (argv.length !== prefix.length + 1 || prefix.some((word, index) => argv[index] !== word))
    return deny("the command is not the configured visual CLI invocation");
  let request;
  try {
    request = JSON.parse(argv.at(-1));
  } catch {
    return deny("the visual request is not JSON");
  }
  if (!isPlainObject(request)) return deny("the visual request is not an object");
  const extra = Object.keys(request).filter((key) => !REQUEST_KEYS.has(key));
  if (extra.length) return deny(`the visual request carries ${extra.join(", ")}`);
  if (request.owner !== sessionID) return deny("the visual request is owned by another session");
  const operations = OPERATIONS[entry.tool];
  if (!operations?.has(request.operation)) return deny(`operation '${request.operation}' is not part of ${entry.tool}`);
  if (!observeClassPermission(permission, request.operation))
    return deny(`the visual plugin did not classify this ${request.operation} request as observe-class (no visual_runtime override)`);
  if (request.features !== undefined) {
    const features = request.features;
    if (!isPlainObject(features) || Object.entries(features).some(([key, value]) => value !== (config.features[key] === true))
      || Object.entries(config.features).some(([key, value]) => value === true && features[key] !== true))
      return deny("the visual request's features differ from the configured plugin");
  }
  if (request.root !== undefined && (config.storeRoot === undefined || request.root !== config.storeRoot))
    return deny("the visual request names a store root other than the configured one");
  if (request.budget !== undefined && (config.budget === undefined || !same(request.budget, config.budget)))
    return deny("the visual request's budget differs from the configured plugin");
  if (request.vision !== undefined && !isPlainObject(request.vision)) return deny("the visual request's vision limits are not an object");
  const mismatch = inputMatches(entry, request.operation, request.input);
  if (mismatch) return deny(mismatch);
  // The gate admitted the tool call with these arguments; the request it became is judged by the same policy.
  const rules = policy || DEFAULT_POLICY;
  const check = checkReviewerTool(entry.tool, entry.tool === "visual_job" ? entry.args : request.input, { policy: rules });
  if (!check.allowed) return deny(check.reason);
  // A lookup sends the name out of the host, so every URL the request names is the policy's to allow first, here
  // as well as in the check above: without a network group no name is looked up at all.
  const urls = visualSourceSelectors(request.input).flatMap(({ url }) => url === undefined ? [] : [url]);
  for (const url of urls) {
    const verdict = rules.urlAllowed(url);
    if (!verdict.allowed) return deny(`${entry.tool} cannot open ${url.slice(0, 200)}: ${verdict.reason}`);
  }
  // A public-looking name that answers with a loopback or private address is the same page by another name.
  const looked = new Set();
  for (const url of urls) {
    let target;
    try { target = new URL(url); } catch { return deny("the source URL cannot be parsed"); }
    if (rules.loopbackOrigins?.includes(target.origin) === true || isPrivateHost(target.hostname) || looked.has(target.hostname)) continue;
    looked.add(target.hostname);
    let addresses;
    try { addresses = await resolve(target.hostname); } catch { return deny(`${target.hostname} could not be resolved before the capture`); }
    const bad = (Array.isArray(addresses) ? addresses : [addresses]).map((entry) => entry?.address ?? entry).find((address) => isPrivateHost(String(address)));
    if (bad) return deny(`${target.hostname} resolves to ${bad}, which is this machine or its network: a review does not render loopback and private addresses`);
  }
  const secret = await secretSource(request.input, typeof input?.workdir === "string" && path.isAbsolute(input.workdir) ? input.workdir : directory);
  if (secret) return deny(secret);
  return { ok: true, request };
}

/** The timeline an observe result names (the CLI's `OVR_RESULT:` line), so later review steps may use it. */
export function observedTimeline(result) {
  const output = result?.output?.output ?? (Array.isArray(result?.content)
    ? result.content.filter((part) => part?.type === "text").map((part) => part.text).join("\n")
    : result?.content ?? "");
  const line = String(output).split("\n").findLast((text) => text.startsWith("OVR_RESULT:"));
  if (!line) return null;
  try {
    const value = JSON.parse(line.slice("OVR_RESULT:".length));
    return typeof value?.timeline_id === "string" ? value.timeline_id : null;
  } catch {
    return null;
  }
}

/**
 * Session permissions for the reviewer host session (defensive; the global '*' allow already permits these):
 * read the visual store and content-addressed media-archive originals. external_directory is asserted on the
 * file's directory glob (core file-access.ts), so the archive grant is `<archive>/*`; its read grant names
 * only 64-character content hashes.
 */
export function reviewerPerceptionReadRules({ visualStoreRoot, mediaArchive } = {}) {
  const store = path.resolve(visualStoreRoot ?? path.join(os.homedir(), ".local/share/opencode-visual/store"));
  const archive = path.resolve(mediaArchive);
  return [
    { action: "external_directory", resource: path.join(store, "*"), effect: "allow" },
    { action: "read", resource: path.join(store, "*"), effect: "allow" },
    { action: "external_directory", resource: path.join(archive, "*"), effect: "allow" },
    { action: "read", resource: path.join(archive, `${"?".repeat(64)}.*`), effect: "allow" },
  ];
}
