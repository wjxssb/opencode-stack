// The worker's turn as it happened: one row per step in time order, each with its status and what it came to.
//
// The pack's action list was a prefix of each call's JSON, 150 characters of arguments and 120 of result, with no
// time. A sandbox answer's `status`, its `next`, a refusal's reason and the user taking the screen over all sit
// past that prefix, so the reviewer of the 2026-11-10 WeChat run could not see that the user had scrolled the page
// during the recording it was judging. Rows here are built from the retained transcript (which has each call's
// times), the process-local capture stream (which has the answers of calls made inside a Code Mode script, where
// the script may have returned only part of them) and the agent screen's journal (the host's record of who held the
// screen and of every recording).
//
// A row keeps the fields that say how a step went, by name, wherever they sit in the answer. It is a digest for
// orientation: the exact record stays one review_context_expand away, and every row names its message.

const ROW_CHARS = 1200;
const TEXT_CHARS = 220;
const NEXT_CHARS = 360;
const GAP_SECONDS = 90;
export const TIMELINE_BUDGET_CHARS = 18000;

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const flat = (text, max) => { const line = String(text).replace(/\s+/g, " ").trim(); return line.length > max ? `${line.slice(0, max - 1)}…` : line; };
const clock = (ms) => new Date(ms).toISOString().slice(11, 19) + "Z";
const day = (ms) => new Date(ms).toISOString().slice(0, 10);
const span = (seconds) => (seconds >= 120 ? `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s` : `${Math.round(seconds * 10) / 10} s`);

// How a step went, by the names tools give it. Scalars under these keys are kept wherever they sit.
const SAID = new Set(["status", "error", "code", "reason", "next", "stopped", "interrupted", "waited", "exit", "closed", "verdict",
  "timed_out", "truncated", "target", "title", "started_at", "ended_at", "record", "recording_id", "heard", "recorded", "opened", "screen", "mode"]);
// Small objects kept whole: what the user did, where a recording lies in its video, what an action changed.
const WHOLE = new Set(["user_control", "control", "recording_seconds", "video_seconds", "not_seen_seconds", "unwatched_before", "clicked", "scrolled",
  "changed", "landed", "seconds"]);
const FIRST = ["status", "error", "code", "reason", "verdict", "user_control", "interrupted", "not_seen_seconds", "next"];
// What a call was for, of its input.
const ASKED = ["intent", "expect", "command", "path", "file", "url", "query", "pattern", "recording_id", "from_seconds", "to_seconds", "seconds",
  "application_id", "agent", "description", "focus", "op", "operation"];

/** The fields of an answer that say how the step went, as "key: value" pairs in the order met. */
export function digest(value, { max = ROW_CHARS } = {}) {
  const pairs = [], seen = new Set();
  const add = (key, text) => { const pair = `${key}: ${text}`; if (!seen.has(pair)) { seen.add(pair); pairs.push(pair); } };
  const visit = (node, trail, depth) => {
    if (depth > 6 || pairs.length >= 28) return;
    if (Array.isArray(node)) { node.slice(0, 6).forEach((item) => visit(item, trail, depth + 1)); return; }
    if (!isObject(node)) return;
    for (const [key, item] of Object.entries(node)) {
      const name = trail ? `${trail}.${key}` : key;
      if (WHOLE.has(key) && item !== null && item !== undefined) add(name, flat(typeof item === "object" ? JSON.stringify(item) : item, 260));
      else if (SAID.has(key) && (typeof item === "string" || typeof item === "number" || typeof item === "boolean")) add(name, flat(item, key === "next" ? NEXT_CHARS : 160));
      else if (key === "error" && isObject(item)) add(name, flat(item.message ?? JSON.stringify(item), 300));
      else if (typeof item === "object") visit(item, key === "output" || key === "result" ? trail : name, depth + 1);
    }
  };
  visit(value, "", 0);
  // How it ended and what to do next lead, so a long answer's row is cut after them and not before
  const rank = (pair) => { const at = FIRST.indexOf(pair.slice(0, pair.indexOf(":")).split(".").at(-1)); return at === -1 ? FIRST.length : at; };
  return flat(pairs.map((pair, index) => ({ pair, index })).sort((a, b) => rank(a.pair) - rank(b.pair) || a.index - b.index).map((entry) => entry.pair).join("; "), max);
}

/** A tool answer's text as a value: its JSON when it is JSON (the host may append a "[media kept: …]" note), else the text. */
function answerOf(text) {
  const body = String(text).replace(/\[media kept: [\s\S]*?\]\s*$/, "").trim();
  if (body.startsWith("{") || body.startsWith("[")) { try { return JSON.parse(body); } catch { /* prose that starts with a brace */ } }
  return body;
}

function asked(input) {
  if (!isObject(input)) return typeof input === "string" ? flat(input, TEXT_CHARS) : "";
  if (typeof input.code === "string") return `script: ${flat(input.code, TEXT_CHARS)}`;
  const named = ASKED.filter((key) => input[key] !== undefined && input[key] !== null && typeof input[key] !== "object")
    .map((key) => `${key}: ${flat(input[key], 140)}`);
  if (named.length) return flat(named.join("; "), 420);
  try { return flat(JSON.stringify(input), TEXT_CHARS); } catch { return ""; }
}

const partsOf = (message) => (Array.isArray(message?.content) ? message.content : Array.isArray(message?.parts) ? message.parts : []);
const idOf = (message) => [message?.id, message?.messageID, message?.messageId].find((value) => typeof value === "string" && value) ?? null;
const createdOf = (message) => { const time = isObject(message?.time) ? message.time.created : message?.time ?? message?.timestamp; return typeof time === "number" ? time : typeof time === "string" ? Date.parse(time) : NaN; };
const roleOf = (message) => message?.type ?? message?.role ?? null;

/** Rows from the retained transcript: what the user said, and every tool call with its times, status and answer. */
function transcriptRows(messages, captured) {
  const inner = new Map();
  for (const entry of Array.isArray(captured) ? captured : []) {
    if (!isObject(entry) || typeof entry.callID !== "string" || entry.tool === "execute") continue;
    if (!inner.has(entry.callID)) inner.set(entry.callID, []);
    inner.get(entry.callID).push(entry);
  }
  const rows = [];
  for (const message of Array.isArray(messages) ? messages : []) {
    if (!isObject(message)) continue;
    const role = roleOf(message), messageID = idOf(message), created = createdOf(message);
    if (role === "user" && Number.isFinite(created)) {
      const text = typeof message.text === "string" ? message.text : partsOf(message).filter((part) => part?.type === "text").map((part) => part.text).join(" ");
      rows.push({ at: created, key: true, text: `USER said: "${flat(text, 300)}"${messageID ? ` (message ${messageID})` : ""}` });
      continue;
    }
    for (const part of partsOf(message)) {
      if (!isObject(part) || part.type !== "tool") continue;
      const state = isObject(part.state) ? part.state : {};
      const time = isObject(part.time) ? part.time : isObject(state.time) ? state.time : {};
      const at = [time.created, time.start, time.ran, created].find((value) => typeof value === "number" && Number.isFinite(value));
      if (at === undefined) continue;
      const end = [time.completed, time.end].find((value) => typeof value === "number");
      const tool = part.name ?? part.tool ?? "tool", callID = part.id ?? part.callID ?? null;
      const status = state.status ?? "unknown";
      const metadata = isObject(state.metadata) ? state.metadata : {};
      const subcalls = Array.isArray(metadata.subcalls) ? metadata.subcalls.filter(isObject) : [];
      const text = Array.isArray(state.content) ? state.content.filter((item) => item?.type === "text").map((item) => item.text).join("\n")
        : typeof state.output === "string" ? state.output : "";
      const media = Array.isArray(state.content) ? state.content.filter((item) => item?.type === "file").length : 0;
      const answer = answerOf(text);
      const failed = status === "error" || subcalls.some((call) => call.status === "error");
      const pieces = [`${tool}${subcalls.length ? `[${subcalls.map((call) => `${call.tool}${call.status && call.status !== "completed" ? ` ${call.status}` : ""}`).join(", ")}]` : ""} ${status}`];
      const want = asked(state.input);
      if (want) pieces.push(want);
      if (state.error) pieces.push(`ERROR: ${flat(isObject(state.error) ? state.error.message ?? JSON.stringify(state.error) : state.error, 420)}`);
      const told = inner.get(callID) ?? [];
      for (const entry of told) {
        const said = digest(isObject(entry.result) ? entry.result.output ?? entry.result : answerOf(entry.result ?? ""), { max: 760 });
        pieces.push(`${entry.tool} answered${entry.status && entry.status !== "completed" ? ` (${entry.status})` : ""}: ${said || "(nothing that says how it went)"}`);
      }
      const returned = isObject(answer) || Array.isArray(answer) ? digest(answer, { max: 600 }) : flat(answer, TEXT_CHARS);
      if (returned) pieces.push(`${subcalls.length ? "script returned" : "answer"}: ${returned}`);
      // A script hands the model only what it returns: an answer's status and next are lost when it returns less.
      else if (subcalls.length && isObject(answer)) pieces.push(`script returned only: ${flat(Object.keys(answer).join(", "), 160) || "(empty)"}${told.length ? "" : " (what the tool itself answered is not in the transcript)"}`);
      else if (isObject(answer)) pieces.push(`answer fields: ${flat(Object.keys(answer).join(", "), 160) || "(empty)"}`);
      if (media) pieces.push(`${media} media`);
      rows.push({
        at, end, key: failed || tool === "review" || /user_control|"mode": ?"human"/.test(text) || told.some((entry) => /user_control/.test(JSON.stringify(entry.result ?? ""))),
        short: `${tool}${subcalls.length ? `[${subcalls.map((call) => call.tool).join(", ")}]` : ""} ${status}`,
        text: flat(pieces.join(" — "), ROW_CHARS) + (messageID ? ` (message ${messageID})` : ""),
      });
    }
  }
  return rows;
}

/** Rows from the agent screen's journal: who held the screen, what was refused, each recording with when it ran. */
function journalRows(events) {
  const rows = [], list = (Array.isArray(events) ? events : []).filter((event) => isObject(event) && typeof event.t === "number");
  const recordings = list.filter((event) => event.kind === "watch" && isObject(event.data) && typeof event.data.seconds === "number")
    .map((event) => ({ id: event.data.recording, from: event.t - event.data.seconds, to: event.t }));
  const within = (t) => { const hit = recordings.find((recording) => t >= recording.from && t <= recording.to); return hit ? ` = second ${Math.round(t - hit.from)} of recording ${hit.id}` : ""; };
  let taken = null;
  for (const event of list) {
    const data = isObject(event.data) ? event.data : {}, where = event.owner ? ` on ${event.owner}` : "";
    let text = null;
    if (event.kind === "control" && data.mode === "human") { taken = event.t; text = `the user took the screen over${where}${within(event.t)}: the agent's calls waited from here`; }
    else if (event.kind === "control" && data.mode === "agent") {
      text = `the user handed the screen back${where}${taken !== null ? ` after ${span(event.t - taken)}` : ""}${within(event.t)}; what they did meanwhile is the user's, not the agent's`;
      taken = null;
    }
    else if (event.kind === "refused") text = `${event.actor === "human" ? "a click by the user" : `the agent's ${data.tool ?? "call"}`} was refused${where}: ${data.reason ?? "no reason recorded"}${data.intent ? ` (intent: ${flat(data.intent, 120)})` : ""}`;
    else if (event.kind === "watch") text = `recording ${data.recording ?? "?"} ended${where}: ran ${clock((event.t - (data.seconds ?? 0)) * 1000)} to ${clock(event.t * 1000)} (${span(data.seconds ?? 0)}), stopped: ${data.stopped ?? "not said"}${data.file ? `, ${data.file}` : ""}`;
    else if (event.kind === "open") text = `sandbox opened${where}${Array.isArray(data.command) ? `: ${flat(data.command.join(" "), 120)}` : ""}`;
    else if (event.kind === "close") text = `sandbox closed${where}`;
    if (text) rows.push({ at: event.t * 1000, key: event.kind !== "open", text: `[screen journal, host record] ${text}` });
  }
  return rows;
}

/**
 * The timeline as pack lines, oldest first, within a character budget. Rows a verdict can turn on (the user's
 * words, the user holding the screen, errors, recordings, reviews) are always whole; when the rest does not fit,
 * the oldest ordinary rows are shortened to tool and status, and the line that says so counts them.
 *
 * @param {unknown[]} messages retained worker transcript
 * @param {{captured?: unknown[], journal?: unknown[], since?: number|null, budget?: number}} [options]
 * @returns {{lines: string[], rows: number, shortened: number, from: string|null, to: string|null}}
 */
export function workTimeline(messages, { captured = [], journal = [], since = null, budget = TIMELINE_BUDGET_CHARS } = {}) {
  const rows = [...transcriptRows(messages, captured), ...journalRows(journal)]
    .filter((row) => since === null || row.at >= since)
    .sort((a, b) => a.at - b.at);
  if (rows.length === 0) return { lines: [], rows: 0, shortened: 0, from: null, to: null };
  let total = rows.reduce((sum, row) => sum + row.text.length + 24, 0), shortened = 0;
  for (const row of rows) {
    if (total <= budget) break;
    if (row.key || !row.short) continue;
    total -= row.text.length - row.short.length;
    row.text = row.short;
    shortened += 1;
  }
  const lines = [];
  let date = null, last = null;
  for (const row of rows) {
    if (day(row.at) !== date) { date = day(row.at); lines.push(`${date} (times are UTC)`); }
    if (last !== null && (row.at - last) / 1000 >= GAP_SECONDS) lines.push(`  · ${span((row.at - last) / 1000)} with no recorded step`);
    const took = typeof row.end === "number" && row.end > row.at ? ` +${span((row.end - row.at) / 1000)}` : "";
    lines.push(`- ${clock(row.at)}${took}  ${row.text}`);
    last = typeof row.end === "number" ? Math.max(row.end, row.at) : row.at;
  }
  if (shortened) lines.push(`(${shortened} earlier ordinary steps are shortened to tool and status to fit; review_context_expand on a message gives its full record)`);
  return { lines, rows: rows.length, shortened, from: new Date(rows[0].at).toISOString(), to: new Date(rows.at(-1).at).toISOString() };
}

// ---- What the request has to come to, as the host and the worker recorded it ------------------------------

// Core's close gate, in the words it has used: a stated criterion still open (a refusal), and since Core 5.47 the
// kernel's own review of delivered media offered once (a hold, not a requirement).
const REFUSAL = /acceptance criteri(?:on|a)|call was held once/i;
// Core's KERNEL_CLOSE_CONTINUATION (session/runner/obligation-continuation.ts), the description of that message
const CLOSE_CHECK = "OpenCode: execution kernel close check";

/**
 * Acceptance conditions on record in the worker's transcript: what the host said when it would not close the
 * request (a tool's refusal, or the message the host put in the transcript; its words are the host's), and the
 * criteria the worker last wrote in its ledger (its words are the worker's). Neither is the user's requirement;
 * they say what "done" was going to be measured against.
 */
export function acceptanceOnRecord(messages) {
  let host = null, ledger = null;
  for (const message of Array.isArray(messages) ? messages : []) {
    const at = createdOf(message);
    // The host's own message at a turn's natural end carries its description, whatever its first words are: an
    // offer there begins "Before your turn ends and closes the request", without the tool call's "held once".
    if (roleOf(message) === "synthetic" && typeof message.text === "string" && (message.description === CLOSE_CHECK || REFUSAL.test(message.text))) {
      host = { tool: message.description === CLOSE_CHECK ? "the host's close check at the turn's end" : "a host message", messageID: idOf(message), at, text: flat(message.text, 1400) };
    }
    for (const part of partsOf(message)) {
      if (!isObject(part) || part.type !== "tool") continue;
      const state = isObject(part.state) ? part.state : {};
      const error = isObject(state.error) ? state.error.message : state.error;
      const answer = Array.isArray(state.content) ? state.content.filter((item) => item?.type === "text").map((item) => item.text).join("\n") : "";
      const said = [error, answer].find((text) => typeof text === "string" && text.length < 20000 && REFUSAL.test(text) && /obligation_resolve|was refused|was held/.test(text));
      if (said) host = { tool: part.name ?? part.tool ?? "tool", messageID: idOf(message), at, text: flat(said, 1400) };
      const criteria = state.input?.ledger?.acceptance_criteria;
      if ((part.name ?? part.tool) === "trace_note" && Array.isArray(criteria) && criteria.length) {
        ledger = { messageID: idOf(message), at, criteria: criteria.slice(0, 12).map((item) => flat(typeof item === "string" ? item : JSON.stringify(item), 500)) };
      }
    }
  }
  return host || ledger ? { host, ledger } : null;
}

// ---- v3.2: what the worker's research rests on ------------------------------------------------------------------

const SUBAGENT_TOOLS = new Set(["subagent", "task"]);
const RESEARCH_ANSWERS_MAX = 6;
const RESEARCH_ANSWER_CHARS = 1400;

/**
 * The answers the worker's subagents returned, newest last: which session answered, what it was asked, how it ended,
 * the record that holds it, and the start of its answer (conclusions come first in a subagent's answer). A review of
 * research reads these before any raw tool output: on 2026-11-12 (ses_e2cc88f33) the reviewer spent its budget on four
 * raw captures and never reached two of the three answers its verdict depended on.
 */
export function researchAnswers(messages, { max = RESEARCH_ANSWERS_MAX, chars = RESEARCH_ANSWER_CHARS } = {}) {
  const found = [];
  for (const message of Array.isArray(messages) ? messages : []) {
    const parts = Array.isArray(message?.content) ? message.content : Array.isArray(message?.parts) ? message.parts : [];
    for (const part of parts) {
      if (!isObject(part) || part.type !== "tool" || !SUBAGENT_TOOLS.has(part.name ?? part.tool)) continue;
      const state = isObject(part.state) ? part.state : {};
      const raw = Array.isArray(state.content) ? state.content.filter((item) => item?.type === "text").map((item) => item.text).join("\n")
        : typeof state.output === "string" ? state.output : "";
      if (!raw) continue;
      const tag = /<subagent\b([^>]*)>/.exec(raw);
      const attrs = tag ? tag[1] : "";
      const sessionID = /sessionID="([^"]+)"/.exec(attrs)?.[1] ?? null;
      const ended = /state="([^"]+)"/.exec(attrs)?.[1] ?? state.status ?? null;
      const body = raw.replace(/<\/?subagent\b[^>]*>/g, "").trim();
      const input = isObject(state.input) ? state.input : {};
      found.push({
        messageID: idOf(message), callID: part.id ?? part.callID ?? null, sessionID, state: ended,
        agent: typeof input.agent === "string" ? input.agent : typeof input.subagent_type === "string" ? input.subagent_type : null,
        asked: typeof input.description === "string" ? flat(input.description, 160) : null,
        chars: body.length,
        start: body.length > chars ? `${body.slice(0, chars - 1).trimEnd()}…` : body,
      });
    }
  }
  return found.slice(-max);
}
