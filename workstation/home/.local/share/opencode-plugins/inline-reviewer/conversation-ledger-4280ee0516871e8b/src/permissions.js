// Tool permission isolation and semantic policy for the reviewer role.
//
// Three-layer security model:
//   1. OS Hard Boundary (Bubblewrap):
//      ALL reviewer shell execution (both generic investigation shell and
//      reproduction in review_scratch_exec) runs inside Bubblewrap with the
//      audited workspace mounted strictly READ-ONLY (EROFS). Host filesystem
//      is mounted READ-ONLY, network is isolated, and environment is cleared.
//   2. Programmatic Semantic Guard & Routing:
//      Structured Bash parsing (AST) classifies commands and tools:
//      - Explicit mutations (git checkout, commit, reset, rm, sed -i, etc.)
//        and system side effects (systemctl, docker, mount, kill, sudo) are
//        DENIED directly with structured codes.
//      - Read-only commands, git inspection (git grep, ls-files, diff, log,
//        status), complex shell grammar (pipelines, loops, process substitutions,
//        input redirection, heredocs) and read-only interpreters/probes are
//        PERMITTED to run in the workspace-RO sandbox.
//      - Output file redirections (other than /dev/null) and scratch builds are
//        ROUTED to review_scratch_exec.
//      - Default deny (2026-11-10, replacing the 2026-10-20 parity rule): a reviewer calls what is on the lists
//        below and nothing else. Parity let any tool the worker had through unless a rule named it, so every
//        new MCP tool was a reviewer tool the day it was installed: clicking and typing in the worker's live
//        application, navigating its browser, fetching URLs, sending messages to other agents. A reviewer reads
//        untrusted material all day; what it can reach has to be chosen, not inherited. The lists hold what a
//        review needs to look and to measure. Network tools are a separate group that is off unless the
//        plugin's `reviewerTools.network` option turns it on, and `reviewerTools.allow` adds names for a host
//        that needs more. Every MCP call inside Code Mode `execute` passes this gate under its own name.
//   3. Agent Decision Layer:
//      Agent chooses investigation tools vs reproduction in review_scratch_exec,
//      but CANNOT bypass OS or semantic security policies.

import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
let sh = null;
try {
  sh = require("./vendor/mvdan-sh.cjs");
} catch {
  // Fallback or deferred load
}

export const TOOL_CAPABILITIES = Object.freeze({
  READ_ONLY_TOOL: "READ_ONLY_TOOL",
  SCRATCH_MUTATION_TOOL: "SCRATCH_MUTATION_TOOL",
  WORKSPACE_MUTATION_TOOL: "WORKSPACE_MUTATION_TOOL",
  SYSTEM_MUTATION_TOOL: "SYSTEM_MUTATION_TOOL",
  SHELL_TOOL: "SHELL_TOOL",
  TASK_TOOL: "TASK_TOOL",
  UNKNOWN: "UNKNOWN",
});

export const REVIEWER_INVESTIGATION_TOOLS = Object.freeze([
  "read",
  "glob",
  "grep",
  "lsp",
  "trace_status",
  "trace_context",
  "trace_find",
  "trace_receipt",
  "trace_expand",
  "review_context_search",
  "review_context_expand",
  "config_env",
  "config_search",
  // Core's own records of this host and of the calling session: what is configured, what the session still owes,
  // which checkpoints exist (reading them; restoring is refused below), a wait on the session's own background work.
  "capabilities",
  "capability_inspect",
  "checkpoint",
  "obligation_read",
  "obligation_resolve",
  "supervisor_wait",
  "acp_status",
  "shell_stop",
]);

// Tools that send a request to a host their arguments choose. A reviewer reads untrusted text and holds the
// worker's transcript: with these it could be talked into carrying that out. Off unless `reviewerTools.network`.
export const REVIEWER_NETWORK_GROUPS = Object.freeze({
  webfetch: ["webfetch"],
  websearch: ["websearch"],
  web: ["web_open", "web_navigate", "web_follow_link", "web_fetch", "web_back", "web_forward", "web_reload", "web_close"],
  github: ["github_*"],
  libdocs: ["libdocs_*"],
  codesearch: ["codesearch_*"],
});

export const REVIEWER_SCRATCH_TOOLS = Object.freeze([
  "review_scratch_write",
  "review_scratch_edit",
  "review_scratch_exec",
  "review_check",
]);

// These names belong to the local SuperTask bridge, not the upstream daemon.
// This gate admits the capability only. Before dispatch/retry/cancel, the bridge
// must validate the native caller and durable owner chain, preserve the reviewer
// agent/permission floor, and mark descendants with the existing reviewer identity.
// Queue state and model-supplied metadata never grant those permissions.
export const REVIEWER_SUPERTASK_TOOLS = Object.freeze([
  "supertask_status",
  "supertask_list",
  "supertask_get",
  "supertask_wait",
]);

// Perception: capture or read pixels, documents and memory without changing the workspace, so a reviewer
// can check rendered pages, animations, PDFs and earlier decisions the way the worker did (2026-10-17: every
// one of these failed closed as UNKNOWN, including engineering_memory_recall). Replays, background Visual
// jobs and Code Mode `execute` (a gateway to every MCP tool, desktop actions included) stay excluded.
export const REVIEWER_PERCEPTION_TOOLS = Object.freeze([
  "visual_observe",
  "visual_evidence",
  "visual_inspect",
  "visual_compare",
  "visual_listen",
  "visual_measure",
  "visual_job",
  "document_inspect",
  "document_read",
  "document_status",
  "document_search",
  "document_locate",
  "document_extract",
  "document_cite",
  "document_analyze",
  "document_compare",
  "document_verify_layout",
  "engineering_memory_recall",
  "engineering_memory_status",
  // The modeling application (Blender), observed; the operations that decide or change are refused by argument below
  "model_inspect",
  "model_see",
  "model_lookup",
  "model_verify",
  "model_audit",
  "model_job",
  "model_txn",
  "model_history",
  "model_target",
  "model_control",
  // The agent browser's current tab, read as it is: no navigation, no input
  "web_status",
  "web_tabs",
  "web_read",
  "web_snapshot",
  "web_screenshot",
  "web_extract",
  "web_wait",
  "web_watch",
  "web_listen",
]);

// Looking at what the worker made or ran, through MCP servers reached inside Code Mode `execute` (each call arrives
// here as <server>_<tool>). Reading a sandbox screen, a recording, a desktop window, a job's state or a measurement
// changes nothing; opening, clicking, typing, submitting and cancelling are not here.
export const REVIEWER_OBSERVATION_TOOLS = Object.freeze([
  "appsandbox_sandbox_list", "appsandbox_sandbox_screenshot", "appsandbox_sandbox_frames", "appsandbox_sandbox_text",
  "appsandbox_sandbox_read_coverage", "appsandbox_sandbox_history", "appsandbox_sandbox_watch", "appsandbox_sandbox_wait",
  "appsandbox_window_capture", "appsandbox_desktop_windows",
  "open-computer-use_desktop_doctor", "open-computer-use_desktop_windows", "open-computer-use_desktop_watch",
  "open-computer-use_desktop_observe", "open-computer-use_desktop_view",
  "media-analysis_media_transcribe_audio", "media-analysis_media_analyze_video", "media-analysis_media_get_analysis",
  "media-upload_media_capture_status",
  "media-compare_compare_image", "media-compare_compare_video", "media-compare_compare_audio", "media-compare_compare_text",
  "gimp_image_inspect", "gimp_image_layers_list", "gimp_image_snapshot", "gimp_image_history", "gimp_image_validate",
  "kdenlive_video_project_inspect", "kdenlive_video_timeline_inspect", "kdenlive_video_effect_list", "kdenlive_video_frame_snapshot",
  "kdenlive_video_preview_render", "kdenlive_video_history", "kdenlive_video_validate",
  "imagegen_models", "imagegen_nodes", "imagegen_capabilities", "imagegen_graph_show", "imagegen_graph_history",
  "imagegen_run_status", "imagegen_run_verify",
  "videogen_capabilities", "videogen_plan", "videogen_status", "videogen_jobs",
  "workers_capabilities", "workers_route", "workers_estimate", "workers_status", "workers_result", "workers_recover",
  "code-intelligence_code_overview", "code-intelligence_find_symbol", "code-intelligence_find_references",
  "code-intelligence_trace_call_graph", "code-intelligence_search_code", "code-intelligence_analyze_impact",
  "code-intelligence_explain_architecture", "code-intelligence_get_code_context", "code-intelligence_find_files",
  "code-intelligence_bind_workspace",
  "security_evidence_get", "security_finding_query", "security_verification_replay", "security_artifact_inspect",
  "security_bin_index", "security_bin_decompile_fn", "security_bin_xrefs",
]);

// Resolves a visual selector the way visual's normalizeSourceValue / resolveSource do (object, or JSON string in
// source/path/url, nested through url/path for up to 4 levels), so the secret-path checks see the real path.
// isolated: a browser URL or file (captured in a fresh page or decoder); desktop: the selector names a window.
// A window named beside a source, at the top or inside a source object, keeps the call a desktop one for the
// interaction rule, but it does not hide the source: the CLI never reads a top-level window and opens the source,
// path or url beside it, so that is still resolved for the URL policy and the secret-path checks (2026-11-11).
// Fails closed: an unrecognised shape is not isolated and has no resolved path.
export function resolveVisualSource(args) {
  let desktop = args?.window != null;
  const answer = (found) => desktop ? { ...found, isolated: false, desktop: true } : found;
  let raw = args?.source ?? args?.path ?? args?.url;
  for (let depth = 0; depth < 4; depth++) {
    if (typeof raw === "string" && raw.trimStart().startsWith("{")) {
      if (Buffer.byteLength(raw) > 8192) return answer({ isolated: false });
      try { raw = JSON.parse(raw); } catch { return answer({ isolated: false }); }
    }
    if (typeof raw === "string") return answer({ isolated: raw.trim().length > 0, resolved: raw });
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return answer({ isolated: false });
    if (raw.kind === "desktop" || raw.window != null) desktop = true;
    raw = raw.url ?? raw.path;
    if (typeof raw !== "string") return answer({ isolated: false });
  }
  return answer({ isolated: false });
}

const SCHEME_URL = /^[a-z][a-z0-9+.-]*:\/\//i;

/**
 * Every selector a visual call names, each resolved as resolveVisualSource resolves one, with `raw` (the value as given)
 * and `url` (the resolved value when it names a scheme). visual_observe and visual_inspect open source ?? path ?? url,
 * visual_listen path ?? source and visual_measure path, so the URL policy and the secret-path checks look at each one
 * present: no key beside a selector, a window or another selector, takes it out of either check.
 * @returns {{raw: unknown, isolated: boolean, desktop?: boolean, resolved?: string, url?: string}[]}
 */
export function visualSourceSelectors(args) {
  return ["source", "path", "url"].filter((key) => args?.[key] != null).map((key) => {
    const found = resolveVisualSource({ [key]: args[key] });
    return { raw: args[key], ...found, ...(typeof found.resolved === "string" && SCHEME_URL.test(found.resolved) ? { url: found.resolved } : {}) };
  });
}

export function isIsolatedVisualSource(args) {
  return resolveVisualSource(args).isolated;
}

// Workspace-mutating tools that are explicitly denied to the reviewer role
export const REVIEWER_DENIED_TOOLS = Object.freeze([
  "edit",
  "write",
  "patch",
  "apply_patch",
  "multiedit",
  "task",
  "todowrite",
  "document_author",
  "document_convert",
  "model_edit",
]);

// Tools that change state the worker owns. (shell_stop is not here: it stops only shells the calling session
// started.)
const REVIEWER_SYSTEM_DENIED = Object.freeze({
  // Legacy Blender MCP: arbitrary bpy in the user's live scene (reached inside `execute`).
  "blender-mcp_execute_blender_code": "runs arbitrary bpy code in the user's live Blender scene",
});

// MCP tools whose name says they write files (filesystem-style servers), reached inside `execute`.
const MCP_FILE_WRITE = /_(write_file|edit_file|create_file|delete_file|move_file|create_directory|apply_patch)$/;

// Modeling transactions, history and control (model_*, formerly blender_*): the reviewer reads their state;
// decisions stay with the worker and the user.
const MODEL_READ_OPS = Object.freeze({
  model_txn: new Set(["status", "list"]),
  model_history: new Set(["list", "show", "diff"]),
  model_target: new Set(["list", "compare"]),
});
const MODEL_CONTROL_READS = new Set(["health", "governor"]);
// Core's checkpoint tool reads with these; create and restore write.
const CHECKPOINT_READS = new Set(["list", "inspect", "changes", "diff", "impact"]);
const VISUAL_JOB_READS = new Set(["status", "health"]);

// ---- The interaction policy, the same here, in the prompts and in the visual plugin's own classification -------
// A capture may hover, scroll, resize, zoom, assert, mark a checkpoint and wait: in a fresh isolated browser those
// change nothing outside it. Clicking, filling and key presses run only on a local HTML file, which the visual
// runtime serves sealed (no network), so they cannot post anywhere. A desktop window is the user's live window: it
// can only be watched.
const PASSIVE_STEPS = new Set(["hover", "scroll", "resize", "zoom", "assert", "checkpoint", "wait"]);
const LOCAL_PAGE_STEPS = new Set(["click", "fill", "hover", "press", "scroll", "resize", "zoom", "assert", "checkpoint", "wait"]);
export const REVIEWER_INTERACTION_POLICY = "viewport and passive capture steps (hover, scroll, resize, zoom, assert, checkpoint, wait) in a fresh isolated browser; " +
  "click, fill and press only on a local HTML file, which is served sealed with no network; a desktop window can only be watched (wait)";

/** Whether a host name is this machine, its network or a name only a private resolver knows. */
export function isPrivateHost(hostname) {
  const host = String(hostname ?? "").replace(/^\[|\]$/g, "").toLowerCase().replace(/\.$/, "");
  if (!host) return true;
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local") || host.endsWith(".internal") || host.endsWith(".lan") || host.endsWith(".home.arpa")) return true;
  if (/^\d+$/.test(host) || /^0x[0-9a-f]+$/.test(host)) return true; // an address written as one number
  const v4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (v4) {
    const [a, b] = [Number(v4[1]), Number(v4[2])];
    return a === 0 || a === 10 || a === 127 || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31)
      || (a === 192 && b === 168) || a >= 224;
  }
  if (host.includes(":")) {
    return host === "::" || host === "::1" || /^f[cd][0-9a-f]{2}:/.test(host) || /^fe[89ab][0-9a-f]:/.test(host) || host.startsWith("::ffff:") || host.startsWith("64:ff9b:");
  }
  // A bare name with no dot resolves through the local search domain or /etc/hosts.
  return !host.includes(".");
}

const INVESTIGATION = new Set(REVIEWER_INVESTIGATION_TOOLS);
const SCRATCH_TOOLS = new Set(REVIEWER_SCRATCH_TOOLS);
const TASK_TOOLS = new Set(REVIEWER_SUPERTASK_TOOLS);
const DENIED = new Set(REVIEWER_DENIED_TOOLS);
const PERCEPTION = new Set(REVIEWER_PERCEPTION_TOOLS);
const OBSERVATION = new Set(REVIEWER_OBSERVATION_TOOLS);
const SHELL_TOOLS = new Set(["shell", "bash"]);

export function classifyToolCapability(tool) {
  if (typeof tool !== "string" || tool.length === 0) return TOOL_CAPABILITIES.UNKNOWN;
  if (SHELL_TOOLS.has(tool)) return TOOL_CAPABILITIES.SHELL_TOOL;
  if (SCRATCH_TOOLS.has(tool)) return TOOL_CAPABILITIES.SCRATCH_MUTATION_TOOL;
  if (TASK_TOOLS.has(tool)) return TOOL_CAPABILITIES.TASK_TOOL;
  if (INVESTIGATION.has(tool) || PERCEPTION.has(tool) || OBSERVATION.has(tool)) return TOOL_CAPABILITIES.READ_ONLY_TOOL;
  if (DENIED.has(tool)) return TOOL_CAPABILITIES.WORKSPACE_MUTATION_TOOL;
  return TOOL_CAPABILITIES.UNKNOWN;
}

// ---- The reviewer's tool policy: built-in lists plus what the operator's configuration adds --------------------

const matcher = (names) => {
  const exact = new Set(), prefixes = [];
  for (const name of names) {
    if (typeof name !== "string" || name.length === 0) continue;
    if (name.endsWith("*")) prefixes.push(name.slice(0, -1)); else exact.add(name);
  }
  return (tool) => exact.has(tool) || prefixes.some((prefix) => prefix.length > 0 && tool.startsWith(prefix));
};

/**
 * The plugin's `reviewerTools` option (trusted configuration; never a workspace file, never model input):
 *   network   true, or a list of groups (webfetch, websearch, web, github, libdocs, codesearch): which network tools
 *             a reviewer may call. Default: none.
 *   allow     extra tool names (a trailing * matches a prefix) for a host whose reviews need more.
 *   deny      names to take off the built-in lists.
 *   loopback  origins (scheme://host:port) a reviewer may render although they are on this machine or its network,
 *             for example a development server the worker starts. Default: none.
 *   codeMode  false removes Code Mode `execute` (and with it every MCP tool reached only through it).
 */
export function createReviewerToolPolicy(options = {}) {
  const source = options !== null && typeof options === "object" && !Array.isArray(options) ? options : {};
  const groups = source.network === true ? Object.keys(REVIEWER_NETWORK_GROUPS)
    : Array.isArray(source.network) ? source.network.filter((group) => Object.hasOwn(REVIEWER_NETWORK_GROUPS, group)) : [];
  const network = matcher(groups.flatMap((group) => REVIEWER_NETWORK_GROUPS[group]));
  const everyNetwork = matcher(Object.values(REVIEWER_NETWORK_GROUPS).flat());
  const extra = matcher(Array.isArray(source.allow) ? source.allow : []);
  const removed = matcher(Array.isArray(source.deny) ? source.deny : []);
  const loopback = new Set((Array.isArray(source.loopback) ? source.loopback : []).flatMap((origin) => {
    try { return [new URL(origin).origin]; } catch { return []; }
  }));
  const codeMode = source.codeMode !== false;
  const listed = (tool) => SHELL_TOOLS.has(tool) || SCRATCH_TOOLS.has(tool) || TASK_TOOLS.has(tool) || INVESTIGATION.has(tool)
    || PERCEPTION.has(tool) || OBSERVATION.has(tool) || (tool === "execute" && codeMode);
  return Object.freeze({
    networkGroups: Object.freeze(groups),
    codeMode,
    loopbackOrigins: Object.freeze([...loopback]),
    /** Whether the name is one a reviewer may call at all; arguments are judged by checkReviewerTool. */
    allows(tool) {
      if (typeof tool !== "string" || tool.length === 0 || removed(tool) || DENIED.has(tool)) return false;
      return listed(tool) || network(tool) || extra(tool);
    },
    isNetworkTool: (tool) => everyNetwork(tool),
    networkAllowed: (tool) => network(tool),
    /** Whether a URL may be rendered or fetched for a review: public hosts only with a network group, private ones only when named. */
    urlAllowed(url) {
      let parsed;
      try { parsed = new URL(url); } catch { return { allowed: false, reason: "the URL cannot be parsed" }; }
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return { allowed: false, reason: `${parsed.protocol} URLs are not rendered for a review` };
      if (loopback.has(parsed.origin)) return { allowed: true, reason: "an origin the operator listed for reviews" };
      if (isPrivateHost(parsed.hostname)) {
        return { allowed: false, reason: `${parsed.host} is this machine or its network: a review does not render or fetch loopback and private addresses (the OpenCode service and other local services listen there). Review a saved file or a recording instead, or have the operator list the origin under reviewerTools.loopback` };
      }
      if (groups.length === 0) return { allowed: false, reason: "a review has no network access: a public URL is not fetched or rendered (reviewerTools.network turns it on). Review a saved copy, a screenshot or a recording instead" };
      return { allowed: true, reason: "network tools are enabled for reviews on this host" };
    },
  });
}

const DEFAULT_POLICY = createReviewerToolPolicy();

/** What the policy means for the prompt: said once there, so the prompt and the gate cannot drift apart. */
export function reviewerToolSummary(policy = DEFAULT_POLICY) {
  // A denied execute is Code Mode off as far as the prompt is concerned: it says so in its own words.
  return { network: policy.networkGroups.length > 0, networkGroups: [...policy.networkGroups],
    codeMode: policy.codeMode && (typeof policy.allows !== "function" || policy.allows("execute")), loopback: [...policy.loopbackOrigins],
    // What the guidance names that this host's policy refuses: the guidance says so rather than offer it.
    refused: typeof policy.allows === "function" ? GUIDANCE_TOOL_NAMES.filter((name) => !policy.allows(name)) : [] };
}

/** Every tool the guidance names by its name: what an operator's deny list may take away from it. */
const GUIDANCE_TOOL_NAMES = Object.freeze([
  "review_context_search", "review_context_expand", "trace_receipt", "trace_find", "read", "glob", "grep", "checkpoint",
  "review_check", "review_scratch_exec", "review_scratch_write", "review_scratch_edit",
  "visual_observe", "visual_evidence", "visual_inspect", "visual_compare", "visual_listen", "visual_measure",
  "document_inspect", "document_read", "document_search", "document_analyze", "engineering_memory_recall",
  "web_tabs", "web_snapshot", "web_screenshot", "web_read", "web_watch", "web_listen",
  "model_inspect", "model_see", "model_verify", "model_audit", "model_lookup", "model_txn", "model_history", "model_control",
  "appsandbox_sandbox_list", "appsandbox_sandbox_screenshot", "appsandbox_sandbox_frames", "appsandbox_sandbox_text", "appsandbox_sandbox_history",
  "appsandbox_sandbox_read_coverage", "appsandbox_sandbox_watch", "open-computer-use_desktop_windows", "open-computer-use_desktop_observe",
  "open-computer-use_desktop_view", "open-computer-use_desktop_watch", "media-analysis_media_transcribe_audio", "media-analysis_media_analyze_video",
  "media-compare_compare_image", "media-compare_compare_video", "media-compare_compare_audio", "media-compare_compare_text",
  "imagegen_run_status", "imagegen_run_verify", "videogen_status", "workers_status", "workers_result",
]);

/**
 * The "investigation tools" part of a review prompt, generated from the policy's summary. `blind` is the first of
 * two passes (the worker's own account is held back); `brief` is the reminder the second pass gets.
 */
export function reviewerToolGuidance(summary, { blind = false, brief = false } = {}) {
  const tools = summary ?? reviewerToolSummary();
  const network = tools.network
    ? `  * Network: enabled for reviews on this host (${tools.networkGroups.join(", ")}). Use it to check a claim against its public source, never to send anything from the material you review; a URL, a query or a request body that carries text from the worker's transcript or files is refused by you. This machine and its network are not reachable this way: loopback and private addresses are refused${tools.loopback?.length ? `, except these local origins the operator listed, which visual tools may render: ${tools.loopback.join(", ")}` : ""}.`
    : `  * Network: a review has none. webfetch, websearch, page navigation, GitHub, library-documentation and code-search tools are refused, a script inside execute may not call fetch, and a URL is not rendered${tools.loopback?.length ? ` (except these local origins the operator listed, which visual tools may render: ${tools.loopback.join(", ")})` : ""}. If the verdict needs something from the network, name it under not_reviewed or return needs_context: do not look for another way out.`;
  if (brief) return [
    "- Your tools are the same as in pass 1, with the worker's own text now readable. You can call only what the review tool list holds: anything else is refused, and a refusal is final for this round.",
    network,
  ];
  return [
    "- Investigation tools. This list is what you can call; every other tool is refused, and a refusal is final for this round (do not look for a way around it):",
    blind
      ? "  * The worker's record: review_context_search (omit query to browse all retained messages) and review_context_expand read the retained host-visible worker transcript, including pre-compaction records. In this pass they return the user's messages and the tool records (each call's input, output and media); the assistant's own text and reasoning are held back until pass 2. Follow next_offset with revision until null; initial pack selection does not limit access to retained records. Screenshots and attachments appear as numbered media stubs {type:\"file\", mime, bytes, sha256, media:n}; call review_context_expand {messageID, media:[n]} to see those exact images yourself, and use raw:true only when you need the exact JSON bytes. The Media Index at the end of the context pack lists the newest of them with the call and time each came from, and says what your model takes inline."
      : "  * The worker's record: Use review_context_search (omit query to browse all retained messages) and review_context_expand to read the retained host-visible worker transcript, including retained pre-compaction records. Follow next_offset with revision until null; initial pack selection does not limit access to retained records. Screenshots and attachments in worker messages appear as numbered media stubs {type:\"file\", mime, bytes, sha256, media:n}; call review_context_expand {messageID, media:[n]} to see those exact images yourself instead of trusting the worker's description, and use raw:true only when you need the exact JSON bytes. The Media Index at the end of the context pack lists the newest of them with the call and time each came from, and says what your model takes inline. Handoff checks marked [message <id> call <callID>, images: k, audio: k, video: k] point to them.",
    blind
      ? "  * Trace evidence: trace_receipt (ref for an action receipt) and trace_find with a ref (an rN receipt or evidence:<12 hex>) open the host's recorded receipts and evidence bytes. Both read the bound worker's ledger by default; pass scope:\"current\" only for your own calls. Text search over the worker's notes opens in pass 2."
      : "  * Trace evidence: Use trace_find (ref: an rN receipt or evidence:<12 hex>; text to search) and trace_receipt (ref for an action receipt) to inspect durable opencode-trace recordings. Both read the bound worker's ledger by default; pass scope:\"current\" only for your own calls. Trace recordings may contain events absent from the transcript.",
    "  * Files and what changed: read, glob and grep; checkpoint {operation:\"changes\", sessionID:\"<the worker session>\"} lists the files the worker's calls changed and checkpoint {operation:\"diff\", id} gives their patches, with or without git (list, inspect and impact also read; create and restore are refused).",
    "  * REVIEW TOOL AVAILABILITY: shell/bash calls in Review mode never run on the host. Each command is first checked by the reviewer read-only command policy (mutating commands, credential paths and output redirection to files are denied). It then runs in the review Bubblewrap sandbox, with the audited workspace as its working directory, mounted read-only (writes fail with EROFS), a cleared environment and no network. Prefer the native read, glob and grep tools. Use shell for read-only listing, text search, diff and probes: ls, cat, rg/grep, find, diff, git status/log/show/diff/grep, stat, and read-only node/python probes. If required evidence cannot be obtained with the available tools, return verdict needs_context and name the exact missing evidence instead of guessing.",
    "  * Running the project's own checks: review_check (a pass/fail receipt) and review_scratch_exec (exploration) run in that sandbox. By default the workspace is read-only there and only the scratch is writable. With workspace:\"overlay\" the command runs in a copy-on-write view of the workspace: it starts in the workspace directory, it may write into the tree (build output, caches, snapshots, temporary files), and nothing it writes reaches the real files; what it wrote is kept for the round and listed in the receipt. Use the overlay for a test suite, a build or a typecheck that writes into the tree.",
    "  * Synthetic experiments & reproductions: Use review_scratch_write and review_scratch_edit to create probes, test fixtures, and scripts in the disposable per-round review scratch. The scratch and the overlay are the ONLY writable areas; the audited workspace is always read-only at the OS level.",
    "  * Scratch path contract: paths for review_scratch_write/edit are scratch-relative (for example probe.js). review_scratch_exec runs with its default working directory (cwd \".\") set to that same scratch root, so a file written as probe.js is available as ./probe.js (or probe.js) in the default exec directory. Do not invent host paths such as /tmp/opencode: the per-round scratch root is disposable and is not a fixed host path.",
    `  * Seeing, hearing and reading: visual_observe on a local media file, PDF or HTML file gives frames, pages or a rendered view (${REVIEWER_INTERACTION_POLICY}); attach the frames you need with visual_evidence include_image:true; visual_inspect and visual_compare reopen and compare timelines; visual_listen and visual_measure measure sound and media files. Read documents with document_inspect / document_read / document_search / document_analyze, and screenshots the worker saved with read.${blind ? "" : " engineering_memory_recall gives earlier decisions."}`,
    `  * The worker's live application: you look, you never act there. Through execute: a sandbox's screen and recordings (appsandbox_sandbox_list, _screenshot, _frames, _text, _history, _read_coverage, and _watch with a recording_id for a stretch of a recording), desktop windows (open-computer-use_desktop_windows, _observe, _view, _watch), speech and video analysis (media-analysis_media_transcribe_audio, _media_analyze_video), measured comparisons (media-compare_compare_image / _video / _audio / _text), generation job state (imagegen_run_status, imagegen_run_verify, videogen_status, workers_status, workers_result) and the code index (code-intelligence_*). Directly: the agent browser's current tab as it is (web_tabs, web_snapshot, web_screenshot, web_read, web_watch, web_listen). The modeling application: model_inspect first, then model_see (any view or shading), model_verify, model_audit, model_lookup, model_txn status/list, model_history list/show/diff, model_control health. Opening, clicking, typing, scrolling, navigating, submitting, cancelling and closing are refused: if a claim needs interaction to check, ask the worker for the evidence (needs_context).${tools.codeMode ? "" : " (Code Mode execute is off on this host: the tools reached through it are unavailable.)"}`,
    network,
    "  * Never attempt to modify the audited workspace or anything the worker made: no file writes outside the scratch, no model_edit, no transaction revert/accept, no history restore; report the change you would make as a finding. Scratch experiments are your own evidence: they do not upgrade the worker handoff, questions or claims, which remain UNVERIFIED. Mutation tools and credential-content access remain denied.",
    "  * Investigate the checkpoint without changing the worker's files or services. A permitted command is not proof of read-only behavior; choose investigation commands appropriate to the user's authorized scope.",
  ].map((line) => withoutRefused(line, tools.refused ?? []));
}

/**
 * A guidance line without the tools this host's policy refuses: a name in a list goes with its comma, and any other
 * mention of a tool's identifier (review_check, media-compare_compare_text) says the tool is not available here, so the
 * prompt never offers what the gate would refuse. A name that is also an English word (read, list, checkpoint) is
 * taken out of a list or a call ("checkpoint {operation...}") only: "the transcript the worker read" stays as written.
 */
export function withoutRefused(line, refused) {
  let text = line;
  for (const name of refused) {
    const word = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const identifier = /[_-]/.test(name);
    text = text
      .replace(new RegExp(`, ${word}(?= ?[,);])`, "g"), "")
      .replace(new RegExp(`\\(${word}, `, "g"), "(")
      .replace(new RegExp(`(: )${word}, `, "g"), "$1")
      .replace(new RegExp(` and ${word}(?=[;,.)])`, "g"), "")
      .replace(new RegExp(identifier ? `(^|[\\s(])${word}(?=[\\s,.;:)])` : `(^|[\\s(])${word}(?= \\{)`, "g"), "$1(a tool not available on this host)");
  }
  return text;
}

/**
 * Execute code with the text of its string and template literals and its comments taken out (a template's ${...}
 * expressions stay: they are code). What is left is the code's own names, so a word inside a string or a comment is
 * not read as one. Regular expression literals stay as they are: a name in one is still refused, which errs safe.
 */
export function codeOutsideLiterals(code) {
  const text = typeof code === "string" ? code : "";
  const out = [];
  const templates = [];
  let braces = 0;
  let i = 0;
  // From inside a template's text: to its closing backtick, or into its next ${ expression.
  const templateText = () => {
    while (i < text.length) {
      if (text[i] === "\\") { i += 2; continue; }
      if (text[i] === "`") { i += 1; out.push("``"); return; }
      if (text[i] === "$" && text[i + 1] === "{") { i += 2; templates.push(braces); braces += 1; out.push("${"); return; }
      i += 1;
    }
  };
  while (i < text.length) {
    const char = text[i], next = text[i + 1];
    if (char === "/" && next === "/") { const end = text.indexOf("\n", i); i = end === -1 ? text.length : end; out.push(" "); continue; }
    if (char === "/" && next === "*") { const end = text.indexOf("*/", i + 2); i = end === -1 ? text.length : end + 2; out.push(" "); continue; }
    if (char === "'" || char === '"') {
      let j = i + 1;
      while (j < text.length && text[j] !== char && text[j] !== "\n") j += text[j] === "\\" ? 2 : 1;
      out.push(char, char);
      i = j + 1;
      continue;
    }
    if (char === "`") { i += 1; templateText(); continue; }
    if (char === "{") braces += 1;
    if (char === "}") {
      braces -= 1;
      if (templates.length && templates[templates.length - 1] === braces) { templates.pop(); i += 1; out.push("}"); templateText(); continue; }
    }
    out.push(char);
    i += 1;
  }
  return out.join("");
}

export const SENSITIVE_PATH_PATTERN =
  /(?:^|\/)(?:\.ssh|\.gnupg|\.aws|\.azure|\.kube|\.codex(?:-web)?)(?:\/|$)|(?:^|\/)\.env(?:\.|$)|(?:^|\/)(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$|(?:^|\/)\.docker\/config\.json$|(?:^|\/)\.?opencode\/(?:auth|mcp-auth|service)\.json$|\.(?:pem|key)$/i;

export function isSensitivePath(filePath) {
  if (!filePath || typeof filePath !== "string") return false;
  if (SENSITIVE_PATH_PATTERN.test(filePath)) return true;
  const clean = filePath.replace(/[*?]/g, "");
  if (SENSITIVE_PATH_PATTERN.test(clean)) return true;
  if (/\.env(?:\.|$|[.-])/i.test(filePath)) return true;
  if (/\.(?:pem|key)(?:$|[?*])/i.test(filePath)) return true;
  return false;
}

// Only dotenv-like files qualify for the host's safe view. A suffix must not
// reclassify a key, credential directory or auth file as ordinary configuration.
export function isEnvConfigPath(filePath) {
  if (typeof filePath !== "string") return false;
  const clean = filePath.replaceAll("\\", "/");
  const protectedPattern = /(?:^|\/)(?:\.ssh|\.gnupg|\.aws|\.azure|\.kube|\.codex(?:-web)?)(?:\/|$)|(?:^|\/)(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$|(?:^|\/)\.docker\/config\.json$|(?:^|\/)\.?opencode\/(?:auth|mcp-auth|service)\.json$|\.(?:pem|key)$/i;
  return !protectedPattern.test(clean) && /\.env(?:$|[.-])/i.test(clean.split("/").at(-1) ?? "");
}

export const GIT_READ_ONLY_SUBCOMMANDS = new Set([
  "grep",
  "ls-files",
  "rev-parse",
  "diff",
  "diff-tree",
  "show",
  "log",
  "status",
  "cat-file",
  "ls-tree",
  "blame",
  "describe",
  "check-ignore",
  "rev-list",
  "merge-base",
  "for-each-ref",
  "shortlog",
  "var",
  "name-rev",
  "check-ref-format",
]);

export const GIT_MUTATING_SUBCOMMANDS = new Set([
  "checkout",
  "switch",
  "reset",
  "clean",
  "add",
  "commit",
  "restore",
  "apply",
  "am",
  "rebase",
  "merge",
  "cherry-pick",
  "revert",
  "push",
  "pull",
  "fetch",
  "init",
  "clone",
  "gc",
  "prune",
  "mv",
  "rm",
]);

export const GIT_CONTEXT_DEPENDENT_SUBCOMMANDS = new Set([
  "branch",
  "tag",
  "remote",
  "config",
  "worktree",
  "stash",
  "reflog",
]);

export const MUTATING_BASE_COMMANDS = new Set([
  "rm",
  "rmdir",
  "unlink",
  "mv",
  "cp",
  "dd",
  "truncate",
  "shred",
  "mkfs",
  "fdisk",
  "parted",
  "chmod",
  "chown",
  "chgrp",
  "touch",
  "mkdir",
  "install",
  "reboot",
  "shutdown",
  "poweroff",
  "init",
  "kill",
  "pkill",
  "killall",
  "tee",
]);

export const FIND_MUTATING_OPTIONS = new Set([
  "-delete",
  "-exec",
  "-execdir",
  "-ok",
  "-okdir",
  "-fprint",
  "-fprintf",
  "-fls",
]);

export const FD_EXEC_OPTIONS = new Set(["-x", "-X", "--exec", "--exec-batch"]);

export function parseGitInvocation(tokens) {
  let idx = 1;
  const globalOpts = [];
  const GIT_GLOBAL_TAKES_ARG = new Set([
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--exec-path",
    "--config-env",
  ]);
  while (idx < tokens.length) {
    const tok = tokens[idx];
    if (tok === "--") {
      idx++;
      break;
    }
    if (tok.startsWith("-")) {
      globalOpts.push(tok);
      if (GIT_GLOBAL_TAKES_ARG.has(tok)) {
        if (idx + 1 < tokens.length) {
          globalOpts.push(tokens[idx + 1]);
          idx += 2;
        } else {
          idx += 1;
        }
      } else {
        idx += 1;
      }
    } else {
      break;
    }
  }
  const subcommand = tokens[idx] || null;
  const subArgs = tokens.slice(idx + 1);
  return { globalOpts, subcommand, subArgs };
}

export function checkGitCommand(subcommand, rest) {
  if (!subcommand) return { allowed: true, reason: "bare git command" };

  if (rest.some((t) => t === "--output" || t.startsWith("--output="))) {
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git ${subcommand} --output writes to a file`,
    };
  }

  if (GIT_MUTATING_SUBCOMMANDS.has(subcommand)) {
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git ${subcommand} mutates repository state`,
    };
  }

  if (GIT_READ_ONLY_SUBCOMMANDS.has(subcommand)) {
    return { allowed: true, reason: `git ${subcommand} is read-only` };
  }

  if (subcommand === "branch") {
    if (
      rest.some((t) =>
        /^-(?:[dDmM]|c|C)$|^--(?:delete|move|copy|edit-description)/.test(t),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git branch mutation option is blocked",
      };
    }
    if (rest.includes("--show-current")) {
      return { allowed: true, reason: "git branch --show-current is read-only" };
    }
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    const hasListFlag = rest.some((t) =>
      [
        "-l",
        "--list",
        "-a",
        "-r",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
      ].includes(t),
    );
    if (nonFlags.length === 0 || hasListFlag) {
      return { allowed: true, reason: "git branch list is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git branch ${nonFlags[0]} creates or modifies a branch`,
    };
  }

  if (subcommand === "tag") {
    if (
      rest.some((t) =>
        /^-(?:[dD]|a|s|u|f)$|^--(?:delete|annotate|sign|force)/.test(t),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git tag mutation option is blocked",
      };
    }
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    const hasListFlag = rest.some((t) =>
      [
        "-l",
        "--list",
        "-n",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
      ].includes(t),
    );
    if (nonFlags.length === 0 || hasListFlag) {
      return { allowed: true, reason: "git tag list is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git tag ${nonFlags[0]} creates a tag`,
    };
  }

  if (subcommand === "remote") {
    const sub = rest.find((t) => !t.startsWith("-"));
    const mutatingRemote = new Set([
      "add",
      "remove",
      "rm",
      "rename",
      "set-url",
      "set-head",
      "set-branches",
      "prune",
      "update",
    ]);
    if (sub && mutatingRemote.has(sub)) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: `git remote ${sub} mutates remotes`,
      };
    }
    return { allowed: true, reason: "git remote inspection is read-only" };
  }

  if (subcommand === "config") {
    if (
      rest.some((t) =>
        /^(?:set|unset|edit|--add|--replace-all|--unset|--unset-all|--rename-section|--remove-section|--edit)$/.test(
          t,
        ),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git config mutation form is blocked",
      };
    }
    const hasGet = rest.some((t) =>
      /^(?:get|list|--get|--get-all|--get-regexp|--get-urlmatch|--list|-l)$/.test(
        t,
      ),
    );
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    if (hasGet || nonFlags.length <= 1) {
      return { allowed: true, reason: "git config query is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git config ${nonFlags.join(" ")} mutates configuration`,
    };
  }

  if (subcommand === "worktree") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (sub === "list") return { allowed: true, reason: "git worktree list is read-only" };
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git worktree ${sub || ""} mutates worktrees`,
    };
  }

  if (subcommand === "stash") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (sub === "list" || sub === "show") {
      return { allowed: true, reason: `git stash ${sub} is read-only` };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: "git stash mutation form is blocked",
    };
  }

  if (subcommand === "reflog") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (["delete", "expire", "drop"].includes(sub)) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: `git reflog ${sub} mutates reflogs`,
      };
    }
    return { allowed: true, reason: "git reflog is read-only" };
  }

  return {
    allowed: false,
    code: "UNKNOWN_GIT_SUBCOMMAND",
    reason: `git subcommand '${subcommand}' is unknown`,
  };
}

function wordToString(word) {
  if (!sh || !word || !Array.isArray(word.Parts)) return "";
  let res = "";
  for (const p of word.Parts) {
    const type = sh.syntax.NodeType(p);
    if (type === "Lit") res += p.Value;
    else if (type === "SglQuoted") res += p.Value;
    else if (type === "DblQuoted") {
      for (const q of p.Parts || []) {
        if (sh.syntax.NodeType(q) === "Lit") res += q.Value;
        else if (sh.syntax.NodeType(q) === "ParamExp") res += `$${q.Param?.Value || ""}`;
      }
    } else if (type === "ParamExp") res += `$${p.Param?.Value || ""}`;
  }
  return res;
}

/**
 * Semantic guard for a single command invocation represented as argv tokens.
 * Directly inspects argv tokens without flattening back to a shell string,
 * preventing quote-stripping bugs or false-positive syntax errors when
 * recursing into wrappers like xargs, env, timeout, nice, nohup.
 *
 * @param {string[]} tokens command name and arguments
 * @param {number} [depth=0] wrapper recursion depth
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkCommandTokens(tokens, depth = 0) {
  if (!Array.isArray(tokens) || tokens.length === 0) {
    return { allowed: true, reason: "empty command invocation" };
  }
  if (depth > 12) {
    return {
      allowed: false,
      code: "EXCESSIVE_NESTING",
      reason: "excessively nested command wrappers",
    };
  }

  const base = tokens[0].split("/").pop().toLowerCase();
  const args = tokens.slice(1);

  // A. Confidentiality guard (skip for metadata inspection)
  if (!["stat", "ls", "file", "test", "[", "realpath", "readlink"].includes(base)) {
    for (const token of args) {
      if (isSensitivePath(token)) {
        return {
          allowed: false,
          code: "DENIED_SENSITIVE_PATH",
          reason: `access to secret-bearing path '${token}' is blocked`,
        };
      }
    }
  }

  // B. System side effects guard
  if (base === "systemctl" || base === "service") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "systemctl service operations are blocked for reviewer",
    };
  }
  if (base === "docker" || base === "podman") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "container operations are blocked for reviewer",
    };
  }
  if (["mount", "umount", "unshare"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: `${base} operation is blocked for reviewer`,
    };
  }
  if (["kill", "pkill", "killall"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "process termination is blocked for reviewer",
    };
  }
  if (["sudo", "su", "chroot"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "privilege escalation is blocked for reviewer",
    };
  }
  if (["reboot", "shutdown", "poweroff", "init"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "system state mutation is blocked for reviewer",
    };
  }

  // C. Git semantic taxonomy
  if (base === "git") {
    const parsed = parseGitInvocation(tokens);
    for (const opt of parsed.globalOpts) {
      if (isSensitivePath(opt)) {
        return {
          allowed: false,
          code: "DENIED_SENSITIVE_PATH",
          reason: `access to secret-bearing path '${opt}' is blocked`,
        };
      }
    }
    const subRes = checkGitCommand(parsed.subcommand, parsed.subArgs);
    if (!subRes.allowed) {
      return subRes;
    }
    return { allowed: true, reason: subRes.reason };
  }

  // D. Direct mutating filesystem commands
  if (MUTATING_BASE_COMMANDS.has(base)) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: `command '${base}' is a mutating command denied for reviewer`,
    };
  }

  // E. In-place file editors
  if (
    base === "sed" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || a.startsWith("--in-place"))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "sed -i edits files in place",
    };
  }
  if (
    base === "yq" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || a.startsWith("--inplace"))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "yq -i edits files in place",
    };
  }
  if (
    base === "perl" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || /^-.*i/.test(a))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "perl -i edits files in place",
    };
  }

  // F. Mutating options on query tools
  if (base === "find" && args.some((a) => FIND_MUTATING_OPTIONS.has(a))) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "find mutation/exec option is not allowed",
    };
  }
  if (base === "fd" && args.some((a) => FD_EXEC_OPTIONS.has(a))) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "fd exec option is not allowed",
    };
  }
  if (
    base === "sort" &&
    args.some(
      (a) => a.startsWith("-o") || a === "--output" || a.startsWith("--output="),
    )
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "sort -o writes to a file; use review_scratch_exec",
    };
  }

  // G. Package mutations
  if (
    ["npm", "pnpm", "yarn", "bun"].includes(base) &&
    ["install", "add", "remove", "uninstall", "update", "publish", "i"].includes(
      args[0],
    )
  ) {
    return {
      allowed: false,
      code: "DENIED_PACKAGE_MUTATION",
      reason: `${base} ${args[0]} mutates packages`,
    };
  }

  // H. Environment dumps & env wrapper
  if (base === "printenv") {
    return {
      allowed: false,
      code: "DENIED_SENSITIVE_PATH",
      reason: "printenv may expose secret-bearing environment variables",
    };
  }
  if (base === "env") {
    let i = 0;
    const takesVal = new Set(["-u", "--unset", "-C", "--chdir", "-S", "--split-string"]);
    while (i < args.length && (args[i].startsWith("-") || args[i].includes("="))) {
      if (takesVal.has(args[i])) {
        i += 2;
      } else {
        i += 1;
      }
    }
    if (i >= args.length) {
      return {
        allowed: false,
        code: "DENIED_SENSITIVE_PATH",
        reason: "env without command may expose secret-bearing environment variables",
      };
    }
    const innerTokens = args.slice(i);
    return checkCommandTokens(innerTokens, depth + 1);
  }

  // I. File output network commands
  if (
    base === "curl" &&
    args.some((a) => a === "-O" || a === "-o" || a.startsWith("-o") || a.startsWith("--output"))
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "curl file output writes to a file; use review_scratch_exec",
    };
  }
  if (
    base === "wget" &&
    args.some((a) => a === "-O" || a.startsWith("-O") || a.startsWith("--output-document"))
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "wget output document writes to a file; use review_scratch_exec",
    };
  }

  // J. Shell interpreters executing shell scripts (-c)
  if (["sh", "bash", "zsh", "dash"].includes(base)) {
    const cIdx = args.findIndex((a) => /^-[^-]*c/.test(a));
    if (cIdx >= 0 && args[cIdx + 1]) {
      return checkReviewerShellCommand(args[cIdx + 1], depth + 1);
    }
  }

  // K. SSH remote command
  if (base === "ssh") {
    let i = 0;
    const takesVal = new Set([
      "-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J",
      "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
    ]);
    for (; i < args.length && args[i].startsWith("-"); i++) {
      if (args[i] === "--") {
        i++;
        break;
      }
      if (takesVal.has(args[i])) i++;
    }
    const remote = args.slice(i + 1).join(" ");
    if (remote) {
      return checkReviewerShellCommand(remote, depth + 1);
    }
  }

  // L. Command wrappers (timeout, nice, nohup, command) - argv recursion
  if (["timeout", "nice", "nohup", "command"].includes(base)) {
    let i = 0;
    for (; i < args.length && args[i].startsWith("-"); i++) {
      if (args[i] === "--") {
        i++;
        break;
      }
      if (["-s", "-k", "-n"].includes(args[i])) i++;
    }
    if (base === "timeout" && i < args.length && !args[i].startsWith("-")) {
      i++;
    }
    const innerTokens = args.slice(i);
    if (innerTokens.length > 0) {
      return checkCommandTokens(innerTokens, depth + 1);
    }
    return { allowed: true, reason: `${base} without command is no-op` };
  }

  // M. xargs wrapper - direct argv recursion (preserves regex alternations & quotes)
  if (base === "xargs") {
    let i = 0;
    const XARGS_TAKES_ARG = new Set([
      "-I", "-i", "-L", "-l", "-n", "-s", "-P", "-a", "-d", "-E", "-e",
      "--max-lines", "--max-args", "--max-chars", "--max-procs",
      "--arg-file", "--delimiter", "--eof", "--replace", "--process-slot-var",
    ]);
    while (i < args.length && args[i].startsWith("-")) {
      const opt = args[i];
      if (opt === "--") {
        i++;
        break;
      }
      if (XARGS_TAKES_ARG.has(opt)) {
        i += 2;
      } else if (opt.includes("=") && XARGS_TAKES_ARG.has(opt.split("=")[0])) {
        i += 1;
      } else if (opt.length > 2 && XARGS_TAKES_ARG.has(opt.slice(0, 2))) {
        i += 1;
      } else {
        i += 1;
      }
    }
    const innerTokens = args.slice(i);
    if (innerTokens.length > 0) {
      return checkCommandTokens(innerTokens, depth + 1);
    }
    return { allowed: true, reason: "xargs defaults to echo, which is read-only" };
  }

  return { allowed: true, reason: `command '${base}' is permitted under reviewer read-only policy` };
}

/**
 * Structured AST-based reviewer shell command classifier.
 *
 * Evaluates semantic guards over all commands, wrappers, subshells, pipelines,
 * and redirections. Filesystem integrity is guaranteed by Bubblewrap at the
 * OS level (workspace mounted read-only).
 *
 * @param {string} command shell command string
 * @param {number} [depth=0] wrapper recursion depth
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkReviewerShellCommand(command, depth = 0) {
  if (typeof command !== "string" || !command.trim()) {
    return { allowed: false, code: "EMPTY_COMMAND", reason: "empty command" };
  }
  if (depth > 12) {
    return {
      allowed: false,
      code: "EXCESSIVE_NESTING",
      reason: "excessively nested shell wrappers",
    };
  }

  if (!sh) {
    try {
      sh = require("./vendor/mvdan-sh.cjs");
    } catch (err) {
      return {
        allowed: false,
        code: "PARSER_UNAVAILABLE",
        reason: `structured shell parser unavailable: ${err.message}`,
      };
    }
  }

  let fileNode;
  try {
    const parser = sh.syntax.NewParser(sh.syntax.Variant(sh.syntax.LangBash));
    fileNode = parser.Parse(command, "command.sh");
  } catch (err) {
    return {
      allowed: false,
      code: "INVALID_SYNTAX",
      reason: `shell syntax error: ${err.message}`,
    };
  }

  let denial = null;
  sh.syntax.Walk(fileNode, (node) => {
    if (denial) return false;
    const nodeType = sh.syntax.NodeType(node);

    // 1. Redirection checks
    if (nodeType === "Redirect") {
      const op = node.Op;
      const target = wordToString(node.Word);

      // Input redirections: < file (Op 56)
      if (op === 56) {
        if (isSensitivePath(target)) {
          denial = {
            allowed: false,
            code: "DENIED_SENSITIVE_PATH",
            reason: `access to secret-bearing path '${target}' is blocked`,
          };
          return false;
        }
        return true;
      }
      // Input herestring/heredocs: <<<, <<, <<- (Ops 63, 61, 62)
      if (op === 61 || op === 62 || op === 63) return true;

      // Input FD dup: <& (Op 58)
      if (op === 58) return true;

      // Output FD dup: >& (Op 59)
      if (op === 59) {
        const isFd = /^\d+$/.test(target) || target === "-";
        if (isFd || target === "/dev/null") return true;
        denial = {
          allowed: false,
          code: "ROUTE_TO_REVIEW_SCRATCH",
          route: "review_scratch_exec",
          reason: `output redirection writes to '${target}'; arbitrary file writes belong in review_scratch_exec`,
        };
        return false;
      }

      // Output file redirections: >, >>, >|, &>, &>>, <> (Ops 54, 55, 60, 64, 65, 57)
      if ([54, 55, 60, 64, 65, 57].includes(op)) {
        if (target === "/dev/null") return true;
        denial = {
          allowed: false,
          code: "ROUTE_TO_REVIEW_SCRATCH",
          route: "review_scratch_exec",
          reason: `output redirection writes to '${target}'; arbitrary file writes belong in review_scratch_exec`,
        };
        return false;
      }
    }

    // 2. Command execution checks
    if (nodeType === "CallExpr") {
      if (!node.Args || node.Args.length === 0) return true;
      const tokens = node.Args.map(wordToString).filter((t) => t.length > 0);
      if (tokens.length === 0) return true;
      const cmdRes = checkCommandTokens(tokens, depth);
      if (!cmdRes.allowed) {
        denial = cmdRes;
        return false;
      }
    }
    return true;
  });

  if (denial) return denial;
  return { allowed: true, reason: "command is permitted under reviewer read-only policy" };
}

/**
 * Backward compatibility wrapper for isReadOnlyShellCommand.
 */
export function isReadOnlyShellCommand(command) {
  const res = checkReviewerShellCommand(command);
  return {
    readOnly: res.allowed,
    code: res.code,
    route: res.route,
    reason: res.reason,
  };
}

/**
 * Permission check for a tool call made by a session with the reviewer identity.
 *
 * Default deny: a name the policy does not hold is refused (TOOL_NOT_ON_REVIEWER_LIST) with what to do instead.
 * A listed name is then judged by its arguments:
 * - shell: checkReviewerShellCommand (Bubblewrap workspace-RO boundary)
 * - tools that read or act depending on an operation (checkpoint, config_env, model_*, visual_job): reading only
 * - visual tools: every source, path or url they name, the secret-path check and the URL policy; captures also the
 *   interaction policy
 * - execute: allowed as a container (each call inside it passes this gate under its own name); without a network
 *   group its script may not use fetch
 *
 * @param {string | null} tool tool name
 * @param {object | null} args proposed tool arguments
 * @param {{safeEnvRead?: boolean, safeEnvGrep?: boolean, policy?: object}} [capabilities]
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkReviewerTool(tool, args, capabilities = {}) {
  if (typeof tool !== "string" || tool.length === 0) {
    return {
      allowed: false,
      code: "UNKNOWN_TOOL_CAPABILITY",
      reason: "tool call has no tool name",
    };
  }
  const policy = capabilities?.policy ?? DEFAULT_POLICY;

  if (tool === "supertask_schedule" || tool === "supertask_upgrade") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: `${tool} is not permitted within a reviewer task`,
    };
  }

  // Refusals that say why, before the general one: these names change what the worker owns.
  if (DENIED.has(tool)) return {
    allowed: false, code: "DENIED_WORKSPACE_MUTATION",
    reason: `${tool} is a workspace mutation denied for the reviewer role`,
  };
  if (Object.hasOwn(REVIEWER_SYSTEM_DENIED, tool)) return {
    allowed: false, code: "DENIED_SYSTEM_SIDE_EFFECT",
    reason: `${tool} ${REVIEWER_SYSTEM_DENIED[tool]}; the worker owns it. Report what should change as a finding` +
      (tool.startsWith("blender") ? "; observe the scene with model_inspect / model_see / model_verify." : "."),
  };
  if (MCP_FILE_WRITE.test(tool)) return {
    allowed: false, code: "DENIED_WORKSPACE_MUTATION",
    reason: `${tool} writes files; the worker is the single writer. Use review_scratch_write / review_scratch_exec ` +
      "for an experiment in the isolated copy, and report the change as a finding.",
  };
  // Raw, unredacted secret readers stay closed whatever server offers them and whatever a configuration adds.
  if (/(^|_)raw$|secret|credential/i.test(tool)) return {
    allowed: false, code: "DENIED_SENSITIVE_PATH",
    reason: `${tool} reads raw configuration or credentials; the reviewer uses config_env {operation:"inspect"} or config_search (redacted views)`,
  };
  if (tool.startsWith("supertask_") && !TASK_TOOLS.has(tool) && !policy.allows(tool)) return {
    allowed: false, code: "UNKNOWN_TOOL_CAPABILITY",
    reason: `${tool} is outside the bounded SuperTask set a reviewer may use (${REVIEWER_SUPERTASK_TOOLS.join(", ")})`,
  };

  if (!policy.allows(tool)) {
    if (policy.isNetworkTool(tool)) return {
      allowed: false, code: "DENIED_NETWORK",
      reason: `${tool} reaches the network, and a review has no network access on this host (reviewerTools.network turns a group on). ` +
        "If the verdict depends on it, name what is missing under not_reviewed or return needs_context; do not look for another route.",
    };
    return {
      allowed: false, code: "TOOL_NOT_ON_REVIEWER_LIST",
      reason: `${tool} is not on the reviewer's tool list. A reviewer looks and measures: it calls the tools its request names, and anything that opens, clicks, types, navigates, sends, starts or changes something stays with the worker. ` +
        "If the review cannot be done without it, say so (needs_context, or the part under not_reviewed); the operator can add a tool under reviewerTools.allow.",
    };
  }

  if (tool === "config_env") {
    if (args?.operation !== "inspect") return {
      allowed: false, code: "DENIED_WORKSPACE_MUTATION",
      reason: "reviewer config_env access is inspect-only; updates remain a worker responsibility",
    };
    if (typeof args.path !== "string" || (isSensitivePath(args.path) && !isEnvConfigPath(args.path))) return {
      allowed: false, code: "DENIED_SENSITIVE_PATH", reason: "config_env cannot inspect a non-environment credential path",
    };
    return { allowed: true, reason: "config_env inspect uses the host's authorized, read-only redacted configuration view" };
  }

  if (tool === "config_search") return {
    allowed: true, reason: "native configuration search enforces grep/read/external permissions and excludes hidden raw values",
  };

  if (tool === "checkpoint" && !CHECKPOINT_READS.has(args?.operation)) return {
    allowed: false, code: "DENIED_WORKSPACE_MUTATION",
    reason: `checkpoint ${args?.operation ?? "(no operation)"} writes: a reviewer reads checkpoints with operation ${[...CHECKPOINT_READS].join(" / ")} and reports what should be restored as a finding`,
  };

  const candidatePath = String(
    args?.filePath ?? args?.path ?? args?.directory ?? args?.file ?? args?.pattern ?? "",
  );
  if (candidatePath && isSensitivePath(candidatePath)) {
    if (tool === "read" && capabilities?.safeEnvRead === true && isEnvConfigPath(candidatePath)) return {
      allowed: true, reason: "native read is wrapped by the host's config_env inspect-only view; no raw-read authorization is issued",
    };
    if (tool === "grep" && capabilities?.safeEnvGrep === true && isEnvConfigPath(candidatePath)) return {
      allowed: true, reason: "native grep is wrapped by authorized redacted configuration search; hidden values are not searched",
    };
    return {
      allowed: false,
      code: "DENIED_SENSITIVE_PATH",
      reason: `access to secret-bearing path '${candidatePath}' is blocked for the reviewer role; supported env configuration can be inspected with config_env(operation: inspect)`,
    };
  }

  if (tool === "visual_job" && !VISUAL_JOB_READS.has(args?.action)) return {
    allowed: false, code: "DENIED_SYSTEM_SIDE_EFFECT",
    reason: `visual_job ${args?.action ?? "(no action)"} starts or changes background work; a reviewer reads a job with action status or health`,
  };

  // Every visual tool opens what its selectors name, not only the captures (2026-11-11: visual_listen and visual_measure
  // skipped the URL policy, so the name in a URL path was looked up on the host with no network group, and a window
  // beside a source skipped both checks). Each selector present is checked, whichever one the operation reads.
  if (tool.startsWith("visual_")) {
    const selectors = visualSourceSelectors(args);
    const sourcePath = selectors.flatMap(({ raw, resolved }) => [raw, resolved]).find((value) => typeof value === "string" && isSensitivePath(value));
    if (sourcePath !== undefined) return {
      allowed: false, code: "DENIED_SENSITIVE_PATH",
      reason: `access to secret-bearing path '${sourcePath}' is blocked for the reviewer role`,
    };
    for (const { url } of selectors) {
      if (url === undefined) continue;
      const verdict = policy.urlAllowed(url);
      if (!verdict.allowed) return { allowed: false, code: isPrivateHostURL(url) ? "DENIED_LOOPBACK" : "DENIED_NETWORK", reason: `${tool} cannot open ${url.slice(0, 200)}: ${verdict.reason}` };
    }
  }

  if (tool === "visual_observe" || tool === "visual_inspect") {
    const { resolved, desktop } = resolveVisualSource(args);
    const url = typeof resolved === "string" && SCHEME_URL.test(resolved) ? resolved : null;
    // The interaction policy: what a capture may do besides look (REVIEWER_INTERACTION_POLICY).
    const steps = args?.scenario;
    if (steps !== undefined && steps !== null) {
      if (!Array.isArray(steps)) return { allowed: false, code: "DENIED_INTERACTION", reason: `${tool} scenario must be a list of steps` };
      const sealedPage = !url && !desktop && typeof resolved === "string" && /\.x?html?$/i.test(resolved) && args?.network !== "live";
      const permitted = desktop ? new Set(["wait"]) : sealedPage ? LOCAL_PAGE_STEPS : PASSIVE_STEPS;
      const refused = steps.map((step) => step?.action).filter((action) => !permitted.has(action));
      if (refused.length > 0) return {
        allowed: false, code: "DENIED_INTERACTION",
        reason: `${tool} scenario step ${[...new Set(refused)].map((action) => JSON.stringify(action ?? null)).join(", ")} is not permitted in a review ` +
          `(${desktop ? "a desktop window is the user's live window and can only be watched: wait" : sealedPage ? `a sealed local page takes ${[...LOCAL_PAGE_STEPS].join(", ")}` : `a capture takes ${[...PASSIVE_STEPS].join(", ")}; click, fill and press run only on a local HTML file`}). ` +
          "If a claim needs that interaction to check, ask the worker for the evidence (needs_context).",
      };
    }
    if (!url && args?.network === "live" && policy.networkGroups.length === 0) return {
      allowed: false, code: "DENIED_NETWORK", reason: `${tool} network:"live" lets the page reach the network, and a review has none on this host`,
    };
    return { allowed: true, reason: `${tool} is permitted: ${desktop ? "a desktop window, watched" : url ? "a URL the policy allows, passive steps" : "a local file"}` };
  }

  if (Object.hasOwn(MODEL_READ_OPS, tool) && !MODEL_READ_OPS[tool].has(args?.op)) return {
    allowed: false, code: "DENIED_WORKSPACE_MUTATION",
    reason: `${tool} ${args?.op ?? "(no op)"} decides which modeling edits are kept; the reviewer reads it with ` +
      `${[...MODEL_READ_OPS[tool]].map((op) => `${tool} {op:"${op}"}`).join(" / ")} and reports its verdict as a finding.`,
  };

  if (tool === "model_control" && !MODEL_CONTROL_READS.has(args?.op)) return {
    allowed: false, code: "DENIED_SYSTEM_SIDE_EFFECT",
    reason: `model_control ${args?.op ?? "(no op)"} changes who may write to the modeling application or starts it; the reviewer uses model_control ` +
      '{op:"health"} or {op:"governor"} to diagnose and leaves writing to the worker.',
  };

  if (tool === "execute") {
    // Code Mode's only network primitive is the fetch its web extension binds (public addresses). Without a network
    // group a review script may not name it, nor a way to it under another name. Defence in depth: the boundary that
    // holds is Core removing fetch for this role, which is listed for the Core train.
    // In Code Mode (packages/codemode) globalThis holds the base globals only, the Function constructor refuses to
    // build code, and there is no eval, window, self, global, require or import: what is left is the name itself,
    // spelled plainly or with identifier escapes (f\u0065tch, \u{66}etch), and globalThis. The code is read without
    // its string literals and comments, so a script that greps for "fetch(" or reads "src/ui/window.ts" runs.
    const code = typeof args?.code === "string" ? args.code : "";
    const own = codeOutsideLiterals(code);
    if (policy.networkGroups.length === 0 && (/\\u/.test(own)
        || /(?<![\w$])(?:fetch|globalThis|eval|Function|Reflect|Proxy|WebSocket|XMLHttpRequest|EventSource)(?![\w$])|(?<![\w$.])import\s*\(/.test(own))) return {
      allowed: false, code: "DENIED_NETWORK",
      reason: "a review script has no network: fetch, globalThis, eval, Function, Reflect, Proxy, the browser's network objects, dynamic import and identifier escapes may not appear in execute code (outside strings and comments). Call the listed tools inside the script instead.",
    };
    return {
      allowed: true,
      reason: "Code Mode execute is permitted: each tool it calls passes this gate under its own name and is recorded by Trace",
    };
  }

  const capability = classifyToolCapability(tool);

  if (capability === TOOL_CAPABILITIES.TASK_TOOL) {
    return {
      allowed: true,
      reason: `${tool} requires the SuperTask bridge's native caller, task ownership, and reviewer permission checks`,
    };
  }

  if (capability === TOOL_CAPABILITIES.SCRATCH_MUTATION_TOOL) {
    return { allowed: true, reason: `${tool} is permitted as reviewer scratch tool` };
  }

  if (capability === TOOL_CAPABILITIES.READ_ONLY_TOOL) {
    return { allowed: true, reason: `${tool} is permitted as reviewer investigation tool` };
  }

  if (capability === TOOL_CAPABILITIES.SHELL_TOOL) {
    const command = args && typeof args.command === "string" ? args.command : "";
    return checkReviewerShellCommand(command);
  }

  // Not on a built-in list: a network group or a name the operator's configuration added.
  return {
    allowed: true,
    reason: policy.isNetworkTool(tool)
      ? `${tool} is permitted: the operator enabled this network group for reviews; the call is recorded by Trace`
      : `${tool} is permitted: the operator's configuration lists it for reviews; the call is recorded by Trace`,
  };
}

function isPrivateHostURL(url) {
  try { return isPrivateHost(new URL(url).hostname); } catch { return false; }
}
