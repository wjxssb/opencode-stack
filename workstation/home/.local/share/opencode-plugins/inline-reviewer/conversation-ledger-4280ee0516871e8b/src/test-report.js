// The tests the worker ran, as a report instead of twelve shell tails.
//
// The pack carried the last twelve shell calls with 400 characters of output each, and the worker's "290 tests
// pass" beside them as prose. Here every run of a test, build, lint or typecheck command the host recorded becomes
// one row: the command, its exit code, the counts its own summary line gives, how long it took and where the full
// output is. What the worker declares about its tests is set against those rows; a declared run the host has no
// record of, or whose recorded counts differ, is said.
//
// Everything is read from host records (the retained transcript's shell calls). A count comes from the runner's
// own summary line and is a diagnostic: the exit code is the authority, and neither is a verdict on what the tests
// cover. A pipeline that ends in a filter reports the filter's exit code, and the row says so.

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const flat = (text, max) => { const line = String(text ?? "").replace(/\s+/g, " ").trim(); return line.length > max ? `${line.slice(0, max - 1)}…` : line; };

// In order of precedence when the simple commands of one line are of different kinds.
const KINDS = [
  ["typecheck", /\b(?:tsc|tsgo|mypy|pyright|typecheck|type-check)\b/],
  ["lint", /\b(?:eslint|ruff(?: check)?|flake8|clippy|biome (?:check|lint)|lint)\b/],
  // node --test is found by nodeTestIn: node's own options may stand between the two words.
  ["test", /\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b|\bbun\s+test\b|\b(?:pytest|py\.test|unittest|jest|vitest|mocha|ctest|rspec|phpunit)\b|\b(?:cargo|go|deno|zig|swift|dotnet|mix|gradle|mvn)\s+test\b|\bmake\s+(?:test|check)\b/],
  ["build", /\b(?:npm|pnpm|yarn|bun)\s+run\s+build\b|\b(?:cargo|go|zig|swift|dotnet)\s+build\b|\bmake(?:\s+(?:all|build))?\s*$|\bcmake\s+--build\b|\b(?:gradle|mvn)\s+(?:build|package|compile)\b/],
];

// node runs tests when --test is among its own options (node --import ./setup.mjs --test). Each option is a flag with
// at most one value; the first word that is neither is the script, and a --test after it is the script's. One pass
// over the words, so a long run of flags costs its length and no more.
function nodeTestIn(segment) {
  let node = null, value = false;
  for (const word of segment.matchAll(/\S+/g)) {
    if (node && /^--test\b/.test(word[0])) return node;
    const flag = word[0].startsWith("-");
    if (node && (flag || value)) { value = flag; continue; }
    node = /(?:^|\W)node$/.test(word[0]) ? word : null;
    value = false;
  }
  return null;
}

// The first check in a simple command names it, and what follows that check's name is handed to it: a path or a
// filter that mentions a linter leaves a test run a test (pytest tests/lint/). A word inside the check's own name
// names it more closely (npm run test:lint is a lint), and a directory changed into is no check (cd tests/lint).
function kindIn(part) {
  const segment = part.replace(/(?<![\w./-])(?:cd|pushd)\s+\S+/g, " ");
  const found = KINDS.map(([kind, pattern]) => {
    const match = pattern.exec(segment), node = kind === "test" ? nodeTestIn(segment) : null;
    const first = node && (!match || node.index < match.index) ? node : match;
    return first ? { at: first.index, end: first.index + first[0].length } : null;
  });
  const first = found.reduce((best, item) => (item && (!best || item.at < best.at) ? item : best), null);
  if (!first) return -1;
  const rest = /\S*/y;
  rest.lastIndex = first.end;
  const name = first.end + rest.exec(segment)[0].length;
  return found.findIndex((item) => item && item.at < name);
}

/** test | build | lint | typecheck, or null for a command that is none of them. */
export function checkKindOf(command) {
  const text = typeof command === "string" ? command : "";
  let found = -1;
  for (const part of text.split(/[;&|()`\n]+/)) {
    const rank = kindIn(part);
    if (rank >= 0 && (found < 0 || rank < found)) found = rank;
  }
  return found < 0 ? null : KINDS[found][0];
}

// A filter at the end of a pipeline decides the exit code unless the command captured the first stage's own: pipefail
// set before the pipeline (set -euo pipefail too), PIPESTATUS read after it, or $? saved before it. A $? read after the
// pipeline is the filter's. |& pipes stderr along with stdout, into the filter all the same.
export function masksStatus(command) {
  const pipe = typeof command === "string" ? /\|&?\s*(?:head|tail|grep|tee|wc|sort|awk|sed|cat|less|cut)\b/.exec(command) : null;
  if (!pipe) return false;
  const before = command.slice(0, pipe.index);
  return !(/-[A-Za-z]*o\s+pipefail\b/.test(before) || /\w="?\$\?/.test(before) || command.includes("PIPESTATUS", pipe.index));
}

const number = (match, index = 1) => (match?.[index] === undefined ? null : Number(match[index]));

// The most of one output that is read, from its end. Every pattern below reads each character a bounded number of
// times, so this bound is far above what a host keeps of one call and only caps the work on a record no host keeps.
const OUTPUT_READ_MAX = 1_000_000;

/**
 * Counts from a runner's own summary, wherever it is in the output: {runner, passed, failed, skipped, total,
 * seconds} with null for what the summary does not say, or null when no known summary is there.
 */
export function parseRunnerSummary(output) {
  const text = typeof output === "string" ? output.slice(-OUTPUT_READ_MAX) : "";
  if (!text) return null;
  // The output is the worker's. No pattern lets two quantifiers split the same characters between them, and no run of
  // blanks crosses a line, so however the output is built it is read in time proportional to its length.
  const all = (pattern, within = text) => [...within.matchAll(pattern)];
  const last = (pattern, within = text) => all(pattern, within).at(-1) ?? null;
  // Every count comes from the summary that was chosen: the first line of its kind from where that summary starts.
  const below = (pattern, start) => { pattern.lastIndex = start; return pattern.exec(text); };
  // node:test (TAP "# pass 12" and the spec reporter's "ℹ pass 12"), from the footer that the last "tests" line begins
  const nodeTests = last(/^(?:#|ℹ)[ \t]*tests[ \t]+(\d+)[ \t]*$/gm);
  if (nodeTests) {
    const get = (name, value = "\\d+") => below(new RegExp(`^(?:#|ℹ)[ \\t]*${name}[ \\t]+(${value})[ \\t]*$`, "gm"), nodeTests.index);
    const ms = get("duration_ms", "[\\d.]+");
    return { runner: "node:test", total: Number(nodeTests[1]), passed: number(get("pass")), failed: number(get("fail")), skipped: (number(get("skipped")) ?? 0) + (number(get("todo")) ?? 0), cancelled: number(get("cancelled")), seconds: ms ? Math.round(Number(ms[1])) / 1000 : null };
  }
  // pytest: "=== 3 failed, 12 passed, 2 skipped in 3.21s ==="
  const pytest = last(/^=+ (.*?) in ([\d.]+)s(?: \([^()\n]*\))? =+[ \t]*$/gm);
  if (pytest && /\b(?:passed|failed|errors?|skipped|deselected|xfailed|no tests ran)\b/.test(pytest[1])) {
    const get = (name) => number(new RegExp(`(?<!\\d)(\\d+) ${name}`).exec(pytest[1]));
    const passed = get("passed") ?? 0, failed = (get("failed") ?? 0) + (get("errors?") ?? 0), skipped = (get("skipped") ?? 0) + (get("xfailed") ?? 0);
    return { runner: "pytest", passed, failed, skipped, total: passed + failed + skipped, seconds: Number(pytest[2]) };
  }
  // bun test: " 12 pass\n 0 fail\n ... Ran 12 tests across 3 files. [1.2s]", the counts above the last "Ran" line and
  // below the one before it
  const runs = all(/^Ran (\d+) tests? across \d+ files?\.(?: \[([\d.]+)(m?s)\])?/gm);
  if (runs.length) {
    const bun = runs.at(-1), previous = runs.at(-2);
    const summary = text.slice(previous ? previous.index + previous[0].length : 0, bun.index);
    const get = (name) => number(last(new RegExp(`^[ \\t]*(\\d+) ${name}[ \\t]*$`, "gm"), summary));
    return { runner: "bun test", total: Number(bun[1]), passed: get("pass"), failed: get("fail"), skipped: get("skip") ?? 0,
      seconds: bun[2] ? (bun[3] === "ms" ? Number(bun[2]) / 1000 : Number(bun[2])) : null };
  }
  // jest / vitest: "Tests:  1 failed, 12 passed, 13 total" / " Tests  12 passed | 1 skipped (13)". The total ends the
  // line, and the counts are what stands before it.
  let jest = null;
  for (const line of text.matchAll(/^[ \t]*Tests:?([ \t].*)$/gm)) {
    const total = /(?:,[ \t]*(\d+) total|[ \t]\((\d+)\))[ \t]*$/.exec(line[1]);
    if (total) jest = { counts: line[1].slice(0, total.index), total: Number(total[1] ?? total[2]) };
  }
  if (jest) {
    const get = (name) => number(new RegExp(`(?<!\\d)(\\d+) ${name}`).exec(jest.counts));
    return { runner: /Test Files/.test(text) ? "vitest" : "jest", passed: get("passed") ?? 0, failed: get("failed") ?? 0, skipped: (get("skipped") ?? 0) + (get("todo") ?? 0), total: jest.total, seconds: null };
  }
  // cargo test: one "test result:" line per binary
  const cargo = all(/^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;/gm);
  if (cargo.length) {
    const sum = (index) => cargo.reduce((total, match) => total + Number(match[index]), 0);
    return { runner: "cargo test", passed: sum(2), failed: sum(3), skipped: sum(4), total: sum(2) + sum(3) + sum(4), seconds: null };
  }
  // python unittest: "Ran 12 tests in 0.5s" then "OK" or "FAILED (failures=1, errors=2)", the verdict below the last
  // Ran line
  const unittest = last(/^Ran (\d+) tests? in ([\d.]+)s[ \t]*$/gm);
  if (unittest) {
    const verdict = below(/^(OK|FAILED)(?: \((.*?)\))?[ \t]*$/gm, unittest.index);
    const get = (name) => number(new RegExp(`${name}=(\\d+)`).exec(verdict?.[2] ?? ""));
    const failed = (get("failures") ?? 0) + (get("errors") ?? 0), skipped = get("skipped") ?? 0, total = Number(unittest[1]);
    return { runner: "unittest", total, failed, skipped, passed: verdict ? total - failed - skipped : null, seconds: Number(unittest[2]) };
  }
  // go test: package result lines ("ok  \tpkg\t0.012s", "FAIL\tpkg [build failed]"). The bare FAIL above "exit
  // status 1" is the run's verdict, not a package.
  const go = all(/^(ok|FAIL)[ \t]+\S+[ \t]+(?:[\d.]+s|\(cached\)|\[)/gm);
  if (go.length) {
    return { runner: "go test", passed: go.filter((match) => match[1] === "ok").length, failed: go.filter((match) => match[1] === "FAIL").length, skipped: 0, total: null, seconds: null, unit: "packages" };
  }
  // mocha: "12 passing (1s)", with "2 pending" and "1 failing" on the lines right below it when there are any
  const mocha = last(/^[ \t]*(\d+) passing\b.*(?:\r?\n[ \t]*(\d+) pending\b.*)?(?:\r?\n[ \t]*(\d+) failing\b.*)?/gm);
  if (mocha) {
    const failed = number(mocha, 3) ?? 0, skipped = number(mocha, 2) ?? 0;
    return { runner: "mocha", passed: Number(mocha[1]), failed, skipped, total: Number(mocha[1]) + failed + skipped, seconds: null };
  }
  return null;
}

const partsOf = (message) => (Array.isArray(message?.content) ? message.content : Array.isArray(message?.parts) ? message.parts : []);
const idOf = (message) => [message?.id, message?.messageID, message?.messageId].find((value) => typeof value === "string" && value) ?? null;

/** Every shell call in the retained transcript as a receipt: the host's record of a command and how it ended. */
export function shellReceipts(messages, { since = null } = {}) {
  const receipts = [];
  for (const message of Array.isArray(messages) ? messages : []) {
    if (!isObject(message)) continue;
    for (const part of partsOf(message)) {
      if (!isObject(part) || part.type !== "tool" || !["shell", "bash"].includes(part.name ?? part.tool)) continue;
      const state = isObject(part.state) ? part.state : {};
      const time = isObject(part.time) ? part.time : isObject(state.time) ? state.time : {};
      const at = [time.created, time.start, time.ran, isObject(message.time) ? message.time.created : null].find((value) => typeof value === "number" && Number.isFinite(value)) ?? null;
      if (since !== null && at !== null && at < since) continue;
      const end = [time.completed, time.end].find((value) => typeof value === "number") ?? null;
      const metadata = isObject(state.metadata) ? state.metadata : {};
      const output = typeof state.output === "string" ? state.output
        : Array.isArray(state.content) ? state.content.filter((item) => item?.type === "text").map((item) => item.text).join("\n")
        : isObject(state.output) && typeof state.output.output === "string" ? state.output.output : "";
      receipts.push({
        command: typeof state.input?.command === "string" ? state.input.command : null,
        exit: Number.isSafeInteger(metadata.exit) ? metadata.exit : Number.isSafeInteger(metadata.exitCode) ? metadata.exitCode
          : isObject(state.output) && Number.isSafeInteger(state.output.exit) ? state.output.exit : null,
        status: typeof state.status === "string" ? state.status : "unknown",
        background: state.input?.background === true || metadata.background === true,
        truncated: metadata.truncated === true || (isObject(state.output) && state.output.truncated === true),
        at, seconds: at !== null && end !== null && end >= at ? Math.round((end - at) / 100) / 10 : null,
        callID: part.id ?? part.callID ?? null, messageID: idOf(message), output,
      });
    }
  }
  return receipts;
}

const sameCommand = (a, b) => flat(a, 4000) === flat(b, 4000);
const CHECK_ROWS_MAX = 24;
const OTHER_ROWS_MAX = 6;

/** The worker's own account of its tests, from the review request's `tests` (a claim until a row agrees). */
export function normalizeDeclaredTests(raw) {
  const out = [];
  for (const entry of (Array.isArray(raw) ? raw : raw === undefined || raw === null ? [] : [raw]).slice(0, 16)) {
    const item = typeof entry === "string" ? { command: entry } : entry;
    if (!isObject(item)) continue;
    const command = [item.command, item.cmd, item.name].find((value) => typeof value === "string" && value.trim());
    if (!command) continue;
    const count = (value) => (Number.isSafeInteger(value) && value >= 0 ? value : null);
    out.push({ command: command.trim().slice(0, 2000), exit: Number.isSafeInteger(item.exit ?? item.exit_code ?? item.exitCode) ? (item.exit ?? item.exit_code ?? item.exitCode) : null,
      passed: count(item.passed ?? item.pass), failed: count(item.failed ?? item.fail), skipped: count(item.skipped ?? item.skip),
      ...(typeof item.log === "string" && item.log ? { log: item.log.slice(0, 400) } : {}) });
  }
  return out;
}

/**
 * The structured test report of one review round.
 *
 * @param {unknown[]} messages the worker's retained transcript
 * @param {{since?: number | null, declared?: unknown}} [options] since: the previous round's time (round 2+)
 */
export function buildTestReport(messages, { since = null, declared = [] } = {}) {
  const all = shellReceipts(messages);
  const windowed = since === null ? all : all.filter((receipt) => receipt.at === null || receipt.at >= since);
  const rows = [];
  // The row of each command by its flattened text (sameCommand's key), so a repeat is found without a pass over rows.
  const rowOf = new Map();
  for (const receipt of windowed) {
    const kind = checkKindOf(receipt.command);
    if (!kind) continue;
    const summary = parseRunnerSummary(receipt.output);
    const key = flat(receipt.command, 4000), repeat = rowOf.get(key);
    const row = {
      kind, command: receipt.command, exit: receipt.exit, status: receipt.status, at: receipt.at, seconds: summary?.seconds ?? receipt.seconds,
      runner: summary?.runner ?? null, passed: summary?.passed ?? null, failed: summary?.failed ?? null, skipped: summary?.skipped ?? null, total: summary?.total ?? null,
      ...(summary?.unit ? { unit: summary.unit } : {}),
      callID: receipt.callID, messageID: receipt.messageID,
      ...(masksStatus(receipt.command) ? { masked: true } : {}), ...(receipt.background ? { background: true } : {}), ...(receipt.truncated ? { truncated: true } : {}),
      runs: (repeat?.runs ?? 0) + 1,
    };
    // The same command run again: its last run is the state, and the row says how many runs there were.
    if (repeat) rows.splice(rows.indexOf(repeat), 1);
    rows.push(row);
    rowOf.set(key, row);
  }
  // A declared command that no row holds is looked for in every shell call, and only the output of the call found is
  // read: the claims never parse every output of the transcript.
  const lastRunOf = (command) => {
    const wanted = flat(command, 4000);
    const receipt = [...all].reverse().find((each) => each.command && flat(each.command, 4000).includes(wanted));
    return receipt ? { ...receipt, ...(parseRunnerSummary(receipt.output) ?? {}) } : undefined;
  };
  const claims = normalizeDeclaredTests(declared).map((item) => {
    const match = [...rows].reverse().find((row) => sameCommand(row.command, item.command) || flat(row.command, 4000).includes(flat(item.command, 4000)))
      ?? lastRunOf(item.command);
    if (!match) return { ...item, observed: null, agrees: null, note: "the retained transcript holds no run of this command" };
    const differs = [];
    if (item.exit !== null && match.exit !== null && item.exit !== match.exit) differs.push(`exit ${match.exit} recorded, ${item.exit} declared`);
    for (const key of ["passed", "failed", "skipped"]) if (item[key] !== null && match[key] !== null && match[key] !== undefined && item[key] !== match[key]) differs.push(`${key} ${match[key]} recorded, ${item[key]} declared`);
    return { ...item, observed: match.callID ?? null, agrees: differs.length === 0, ...(differs.length ? { note: differs.join("; ") } : {}) };
  });
  const other = windowed.filter((receipt) => !checkKindOf(receipt.command) && receipt.command).slice(-OTHER_ROWS_MAX)
    .map((receipt) => ({ command: receipt.command, exit: receipt.exit, status: receipt.status, at: receipt.at, callID: receipt.callID, messageID: receipt.messageID }));
  return {
    shells: windowed.length, checks: rows.slice(-CHECK_ROWS_MAX), omitted: Math.max(0, rows.length - CHECK_ROWS_MAX), declared: claims, other,
    otherOmitted: Math.max(0, windowed.filter((receipt) => !checkKindOf(receipt.command) && receipt.command).length - OTHER_ROWS_MAX),
    ...(since !== null ? { since: new Date(since).toISOString() } : {}),
  };
}

const when = (at) => (typeof at === "number" ? new Date(at).toISOString().slice(11, 19) + "Z" : "time unknown");

/** The report as pack lines (section 7e). */
export function testReportLines(report) {
  if (!isObject(report)) return ["_(none collected — no shell record was read this round; absence does not establish that no tests ran)_"];
  const lines = [
    `Shell calls the host recorded${report.since ? ` since the previous round (${report.since})` : ""}: ${report.shells}. Rows below are runs of test, build, lint and typecheck commands, each from its own record.`,
    "The exit code is the authority; counts are read from the runner's own summary line and are a diagnostic. None of it says what the tests cover. A row is the worker's run on the worker's checkpoint: to state that tests pass on the candidate you review, run them yourself with review_check and cite its receipt.",
  ];
  if (report.checks.length === 0) lines.push("_No test, build, lint or typecheck command was recorded in this window._");
  for (const row of report.checks) {
    // A unit other than tests (go test counts packages) is said beside the counts, with or without a total.
    const counts = row.runner
      ? `${row.runner}: ${[row.passed !== null ? `${row.passed} passed` : null, row.failed !== null ? `${row.failed} failed` : null, row.skipped ? `${row.skipped} skipped` : null, row.total !== null ? `${row.total} total` : null].filter(Boolean).join(", ")}${row.unit ? ` (${row.unit})` : ""}`
      : "no runner summary recognised in its output";
    const flags = [row.masked ? "PIPELINE: the exit code is the last stage's, not the test command's" : null, row.background ? "ran in the background: this is its launch record" : null,
      row.truncated ? "output truncated by the host" : null, row.runs > 1 ? `run ${row.runs} times; this is the last` : null,
      row.exit !== null && row.exit !== 0 ? "FAILED" : null, row.exit === 0 && row.failed ? "exit 0 with failures in the summary" : null].filter(Boolean);
    lines.push(`- [${row.kind}] \`${flat(row.command, 300)}\` · exit ${row.exit ?? "unknown"} · ${counts}${row.seconds !== null ? ` · ${row.seconds} s` : ""} · ${when(row.at)}${flags.length ? ` · ${flags.join("; ")}` : ""}${row.messageID ? ` · message ${row.messageID}` : ""}`);
  }
  if (report.omitted > 0) lines.push(`(+${report.omitted} earlier check commands not listed)`);
  if (report.declared.length > 0) {
    lines.push("", "What the worker declares about its tests (a claim; set against the records above):");
    for (const item of report.declared) {
      const said = [item.exit !== null ? `exit ${item.exit}` : null, item.passed !== null ? `${item.passed} passed` : null, item.failed !== null ? `${item.failed} failed` : null, item.skipped !== null ? `${item.skipped} skipped` : null].filter(Boolean).join(", ") || "no counts";
      lines.push(`- \`${flat(item.command, 300)}\` — declared: ${said} — ${item.agrees === true ? "a recorded run agrees" : item.agrees === false ? `DIFFERS from the record: ${item.note}` : `UNRECORDED: ${item.note}`}`);
    }
  }
  if (report.other.length > 0) {
    lines.push("", `Other shell calls (the last ${report.other.length}${report.otherOmitted ? ` of ${report.other.length + report.otherOmitted}` : ""}; review_context_expand on a message gives the output):`);
    for (const row of report.other) lines.push(`- \`${flat(row.command, 200)}\` · exit ${row.exit ?? "unknown"} · ${when(row.at)}${row.messageID ? ` · message ${row.messageID}` : ""}`);
  }
  return lines;
}
