// Verdict schema v2: what a review round found, as data.
//
// A v1 verdict was {verdict, reason, feedback}: prose that nothing could track. A second round could not say which
// of the first round's points were fixed, a small remark failed a review the same way a wrong result did, and a
// worker that argued long enough could talk a finding away. Here a round answers with findings that have an id, a
// severity, a place and evidence; the host keeps them in a ledger across rounds, and the verdict is derived from it:
//
//   - only an open (or regressed) blocker fails a review;
//   - an id is the same finding in every round;
//   - a finding leaves the ledger as fixed, or as withdrawn when the round cites evidence the ledger did not have.
//     An answer that is silent about an open finding, or withdraws it with nothing new, leaves it open;
//   - a claim about a mechanical fact (tests pass, the build succeeds) is confirmed only by a check receipt the
//     reviewer's own run produced in this round.
//
// The reviewer writes its reasoning as prose first and this structure last. Everything here is normalization and
// bookkeeping of the reviewer's answer: no text is interpreted as an instruction.

import { createHash } from "node:crypto";

export const VERDICT_SCHEMA = 2;
export const SEVERITIES = Object.freeze(["blocker", "major", "minor"]);
export const FINDING_STATUSES = Object.freeze(["open", "fixed", "regressed", "withdrawn"]);
export const CLAIM_STATUSES = Object.freeze(["confirmed", "refuted", "unverified"]);
/** What a worker's claim is about. The mechanical kinds are settled by a command's exit status. */
export const CLAIM_KINDS = Object.freeze([
  "test_pass", "build_pass", "lint_pass", "typecheck_pass", "behavior", "file_delivered", "media", "acceptance",
  "compatibility", "performance", "other",
]);
export const MECHANICAL_CLAIM_KINDS = Object.freeze(["test_pass", "build_pass", "lint_pass", "typecheck_pass"]);
/** A refuted claim of one of these kinds means the delivered result is not what was reported. */
const LOAD_BEARING_CLAIM_KINDS = new Set(["test_pass", "build_pass", "typecheck_pass", "behavior", "file_delivered", "media", "acceptance"]);
const CHECK_KIND_FOR_CLAIM = Object.freeze({ test_pass: ["test"], build_pass: ["build"], lint_pass: ["lint"], typecheck_pass: ["typecheck", "build"] });

export const FINDING_LIMITS = Object.freeze({
  perRound: 40, ledger: 120, title: 300, text: 2000, where: 400, repro: 1000, note: 600, kind: 48,
  evidence: 12, evidenceItem: 200, claims: 16, notReviewed: 24, notReviewedItem: 400, history: 12,
});

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const text = (value, max) => (typeof value === "string" ? value.replace(/\s+/g, " ").trim().slice(0, max) : "");
const lower = (value) => (typeof value === "string" ? value.trim().toLowerCase() : "");
const list = (value) => (Array.isArray(value) ? value : value === undefined || value === null ? [] : [value]);
const unique = (values) => [...new Set(values)];

function evidenceList(value) {
  return unique(list(value)
    .map((item) => (typeof item === "string" ? item : isObject(item) ? item.id ?? item.ref ?? item.checkID ?? JSON.stringify(item) : ""))
    .map((item) => text(item, FINDING_LIMITS.evidenceItem))
    .filter(Boolean)).slice(0, FINDING_LIMITS.evidence);
}

/** F12, f12 and "12" name the same ledger entry; anything else is not an id. */
export function findingID(value) {
  const match = /^f?(\d{1,4})$/i.exec(typeof value === "number" ? String(value) : typeof value === "string" ? value.trim() : "");
  return match ? `F${Number(match[1])}` : null;
}

function severityOf(value, reviewerVerdict, notes, label) {
  const said = lower(value);
  if (SEVERITIES.includes(said)) return said;
  const mapped = { critical: "blocker", severe: "blocker", high: "blocker", p0: "blocker", p1: "blocker", important: "major", medium: "major",
    p2: "major", low: "minor", nit: "minor", trivial: "minor", info: "minor", p3: "minor" }[said];
  if (mapped) return mapped;
  // No usable severity. A reviewer that asked for changes meant that something has to change: its unlabelled
  // findings carry that weight. Under any other verdict an unlabelled remark does not fail the review.
  const inferred = reviewerVerdict === "changes_requested" ? "blocker" : "major";
  notes.push(`${label}: severity ${JSON.stringify(value ?? null)} is not blocker|major|minor; taken as ${inferred}`);
  return inferred;
}

function statusOf(value) {
  const said = lower(value);
  if (FINDING_STATUSES.includes(said)) return said;
  return { resolved: "fixed", addressed: "fixed", closed: "fixed", "still open": "open", unresolved: "open", new: "open",
    reopened: "regressed", regression: "regressed", retracted: "withdrawn", invalid: "withdrawn" }[said] ?? "open";
}

/** The findings a round reported, normalized. Entries that say nothing are dropped and named in `notes`. */
export function normalizeFindings(raw, { reviewerVerdict = null } = {}) {
  const notes = [];
  const findings = [];
  const entries = list(raw);
  for (const [index, entry] of entries.slice(0, FINDING_LIMITS.perRound).entries()) {
    const item = typeof entry === "string" ? { title: entry } : entry;
    const label = `findings[${index}]`;
    if (!isObject(item)) { notes.push(`${label}: not an object; dropped`); continue; }
    const id = findingID(item.id);
    const title = text(item.title ?? item.summary ?? item.text ?? item.description ?? item.defect, FINDING_LIMITS.title);
    const body = text(item.text ?? item.description ?? item.detail ?? item.details, FINDING_LIMITS.text);
    const status = statusOf(item.status);
    // A status report on a ledger entry needs only its id; a new finding has to say what it found.
    if (!id && !title) { notes.push(`${label}: no id and no title; dropped`); continue; }
    findings.push({
      id,
      ...(title ? { title } : {}),
      ...(body && body !== title ? { text: body } : {}),
      ...(item.severity !== undefined || !id
        ? { severity: severityOf(item.severity, reviewerVerdict, notes, label) } : {}),
      ...(text(item.kind ?? item.category, FINDING_LIMITS.kind) ? { kind: text(item.kind ?? item.category, FINDING_LIMITS.kind).toLowerCase().replace(/[^a-z0-9_]+/g, "_") } : {}),
      ...(text(item.where ?? item.location ?? item.file, FINDING_LIMITS.where) ? { where: text(item.where ?? item.location ?? item.file, FINDING_LIMITS.where) } : {}),
      evidence: evidenceList(item.evidence ?? item.receipts),
      ...(text(item.repro ?? item.reproduce, FINDING_LIMITS.repro) ? { repro: text(item.repro ?? item.reproduce, FINDING_LIMITS.repro) } : {}),
      status,
      ...(text(item.note ?? item.reason, FINDING_LIMITS.note) ? { note: text(item.note ?? item.reason, FINDING_LIMITS.note) } : {}),
    });
  }
  if (entries.length > FINDING_LIMITS.perRound) notes.push(`${entries.length - FINDING_LIMITS.perRound} findings past the first ${FINDING_LIMITS.perRound} were not recorded`);
  return { findings, notes };
}

// ---- Claims ---------------------------------------------------------------------------------------------

// The subjects a vague claim can have include the tests themselves: "tests pass" names no test, count or command.
const VAGUE = /^(?:(?:all |everything |it |this |the (?:code|change|fix|feature|work|implementation) |(?:all (?:(?:of )?the )?|the )?(?:tests?|test suite|suite) )?(?:is |are |was |were |ha(?:s|ve) (?:been )?)?(?:(?:now |all |fully |completely |properly |correctly |well )*(?:works?|working|done|fixed|complete[d]?|finished|good|fine|ok(?:ay)?|correct|clean|ready|stable|robust|implemented|tested|verified|green|passing|passes|passed|pass))(?: (?:well|fine|now|correctly|properly|as expected))*)[.!]*$/i;
const VAGUE_ZH = /^(?:(?:已经?|全部|都|现在|功能|代码|修改|改动|问题|一切)*(?:正常|没问题|完成了?|好了|可以了|修好了|修复了|通过了?|没有问题|工作正常|测试通过|已验证|已测试))[。！.!]*$/;

/** A claim that nothing could prove wrong ("works well", "tests pass" with no count, command or scope). */
export function isVagueClaim(value) {
  const claim = typeof value === "string" ? value.trim() : "";
  if (claim.length === 0) return true;
  if (claim.length > 120 || /\d|[/`]|\.[a-z]{1,5}\b/i.test(claim)) return false;
  return VAGUE.test(claim) || VAGUE_ZH.test(claim);
}

function inferClaimKind(claim) {
  const said = claim.toLowerCase();
  if (/\b(typecheck|type-check|tsc|tsgo|mypy|pyright)\b|类型检查/.test(said)) return "typecheck_pass";
  if (/\b(lint|eslint|ruff|clippy|flake8)\b/.test(said)) return "lint_pass";
  if (/\b(tests?|suite|pytest|node --test|bun test|cargo test|go test|jest|vitest|specs?)\b.*\b(pass|passed|passes|passing|green|exit(?:s|ed)? 0|succeed|ok)\b|\b\d+\s*(?:\/\s*\d+\s*)?(?:tests?|specs?)\b|测试.*(?:通过|全过)|\bexit(?:s|ed)? 0\b/.test(said)) return "test_pass";
  if (/\b(build|builds|compiles?|compiled|bundle[sd]?)\b.*\b(pass|passes|succeed|succeeds|succeeded|clean|ok|exit 0)\b|构建.*(?:通过|成功)|编译.*(?:通过|成功)/.test(said)) return "build_pass";
  if (/\b(recording|video|audio|screenshot|image|frame|seconds?|minutes?|page \d|pages \d|slides?|watch(?:ed)?|played|render(?:ed)?)\b|录像|视频|音频|截图|图片|播放|第\s*\d+\s*(?:秒|页)/.test(said)) return "media";
  if (/\b(acceptance|criteri(?:on|a)|requirement)\b|验收/.test(said)) return "acceptance";
  if (/\b(backward|compatib|old (?:files?|records?|results?) (?:still )?(?:read|load|work))/.test(said)) return "compatibility";
  if (/\b(faster|slower|latency|throughput|p\d{2}\b|ms\b|tokens? per)\b/.test(said)) return "performance";
  if (/\b(exists?|created|written|saved|delivered|is at|lives at|file)\b|已(?:创建|保存|写入)/.test(said) && /[/.]/.test(claim)) return "file_delivered";
  return "behavior";
}

/** A short key that is the same for the same claim text in a later round. */
export const claimKey = (claim) => createHash("sha256").update(String(claim).toLowerCase().replace(/\s+/g, " ").trim()).digest("hex").slice(0, 10);

/**
 * The worker's claims as typed check items: {id, kind, text, evidence, key}. They are what the worker says, never
 * evidence. A string keeps its text whole (the schema's own limits apply, nothing is clipped here); an object may
 * name its kind and the evidence it rests on.
 */
export function normalizeClaims(raw) {
  const claims = [];
  for (const entry of list(raw).slice(0, FINDING_LIMITS.claims)) {
    const item = typeof entry === "string" ? { text: entry } : entry;
    if (!isObject(item)) continue;
    const said = typeof (item.text ?? item.claim ?? item.c) === "string" ? String(item.text ?? item.claim ?? item.c).trim() : "";
    if (!said) continue;
    const named = lower(item.kind ?? item.type).replace(/[^a-z_]/g, "_");
    const kind = CLAIM_KINDS.includes(named) ? named : inferClaimKind(said);
    claims.push({
      id: `C${claims.length + 1}`,
      kind,
      ...(CLAIM_KINDS.includes(named) ? {} : { kind_inferred: true }),
      text: said,
      evidence: evidenceList(item.evidence ?? item.receipts ?? item.refs),
      key: claimKey(said),
      ...(isVagueClaim(said) ? { vague: true } : {}),
    });
  }
  return claims;
}

/** A claim as one prompt line; also what older readers (the projection, the TUI) get as a string. */
export const claimLine = (claim) => `${claim.id} [${claim.kind}${claim.vague ? ", vague" : ""}] ${claim.text}${claim.evidence?.length ? ` (the worker cites: ${claim.evidence.join(", ")})` : ""}`;

/**
 * The reviewer's answer per claim, checked against what the host knows.
 *
 * @param {unknown} raw the verdict's `claims`
 * @param {object[]} asked normalizeClaims() of the request
 * @param {object[]} receipts this round's check receipts (scratch.listChecks), host-generated
 */
export function settleClaims(raw, asked = [], receipts = []) {
  const notes = [];
  const answers = new Map();
  for (const entry of list(raw).slice(0, FINDING_LIMITS.claims * 2)) {
    if (!isObject(entry)) continue;
    const match = /^c?(\d{1,3})$/i.exec(typeof entry.id === "number" ? String(entry.id) : typeof (entry.id ?? entry.claim_id) === "string" ? String(entry.id ?? entry.claim_id).trim() : "");
    if (!match) continue;
    const status = lower(entry.status);
    answers.set(`C${Number(match[1])}`, {
      status: CLAIM_STATUSES.includes(status) ? status : { verified: "confirmed", true: "confirmed", false: "refuted", failed: "refuted", unknown: "unverified" }[status] ?? "unverified",
      evidence: evidenceList(entry.evidence ?? entry.receipts),
      ...(text(entry.note ?? entry.reason, FINDING_LIMITS.note) ? { note: text(entry.note ?? entry.reason, FINDING_LIMITS.note) } : {}),
      ...(findingID(entry.finding) ? { finding: findingID(entry.finding) } : {}),
    });
  }
  const passed = new Map();
  for (const receipt of Array.isArray(receipts) ? receipts : []) {
    if (typeof receipt?.checkID === "string") passed.set(receipt.checkID, receipt);
  }
  const claims = asked.map((claim) => {
    const answer = answers.get(claim.id);
    const settled = { id: claim.id, kind: claim.kind, key: claim.key, status: answer?.status ?? "unverified",
      evidence: answer?.evidence ?? [], ...(answer?.note ? { note: answer.note } : {}), ...(answer?.finding ? { finding: answer.finding } : {}) };
    if (!answer) settled.note = "the reviewer gave no status for this claim";
    // A claim nothing could prove wrong is not confirmed by agreeing with it.
    if (claim.vague && settled.status === "confirmed") {
      settled.status = "refuted";
      settled.host_note = "vague claim: it names nothing that could be checked, so it counts as failed until it is restated as a fact";
      notes.push(`${claim.id}: confirmed by the reviewer, but the claim is unfalsifiable; counted as failed`);
    }
    // "Tests pass" is a fact about a command's exit status. Only a receipt from the reviewer's own run in this
    // round says so; quoted output, the worker's log or a reading of the code does not.
    if (MECHANICAL_CLAIM_KINDS.includes(claim.kind) && settled.status === "confirmed") {
      const kinds = CHECK_KIND_FOR_CLAIM[claim.kind];
      const backing = settled.evidence.map((ref) => passed.get(ref)).filter(Boolean);
      const good = backing.find((receipt) => (receipt.status === "passed" || receipt.status === "identical")
        && (kinds.includes(receipt.kind) || receipt.kind === "generic") && receipt.currentCandidateApplicable !== false);
      if (!good) {
        settled.status = "unverified";
        settled.host_note = backing.length
          ? `the cited check receipt (${backing.map((receipt) => `${receipt.checkID.slice(0, 16)}… ${receipt.status}`).join(", ")}) did not pass on the current candidate`
          : "no review_check receipt from this round backs it: a mechanical fact is confirmed only by the reviewer's own run";
        notes.push(`${claim.id}: "confirmed" without a passing review_check receipt from this round; recorded as unverified`);
      } else settled.receipt = good.checkID;
    }
    return settled;
  });
  return { claims, notes };
}

export function claimTally(claims) {
  const tally = { confirmed: 0, refuted: 0, unverified: 0 };
  for (const claim of Array.isArray(claims) ? claims : []) if (tally[claim.status] !== undefined) tally[claim.status] += 1;
  return tally;
}

// ---- The ledger -------------------------------------------------------------------------------------------

export function emptyLedger() {
  return { schema: 1, next: 1, findings: [] };
}

/**
 * A stored ledger as it is used; a record written before v2 has none, and anything unreadable is empty. An entry
 * stored before prose findings were marked reads as it was written and counts as one a structured round recorded:
 * its kind cannot tell the two apart.
 */
export function normalizeLedger(raw) {
  if (!isObject(raw) || !Array.isArray(raw.findings)) return emptyLedger();
  const findings = raw.findings.filter((item) => isObject(item) && findingID(item.id)).map((item) => ({
    id: findingID(item.id),
    severity: SEVERITIES.includes(item.severity) ? item.severity : "major",
    kind: typeof item.kind === "string" ? item.kind : "unstructured",
    ...(item.prose === true ? { prose: true } : {}),
    title: text(item.title, FINDING_LIMITS.title) || "(no title recorded)",
    ...(typeof item.text === "string" && item.text ? { text: item.text.slice(0, FINDING_LIMITS.text) } : {}),
    ...(typeof item.where === "string" && item.where ? { where: item.where.slice(0, FINDING_LIMITS.where) } : {}),
    ...(typeof item.repro === "string" && item.repro ? { repro: item.repro.slice(0, FINDING_LIMITS.repro) } : {}),
    evidence: evidenceList(item.evidence),
    status: FINDING_STATUSES.includes(item.status) ? item.status : "open",
    opened: isObject(item.opened) ? { round: item.opened.round ?? null, reviewID: item.opened.reviewID ?? null } : { round: null, reviewID: null },
    updated: isObject(item.updated) ? { round: item.updated.round ?? null, reviewID: item.updated.reviewID ?? null } : { round: null, reviewID: null },
    history: Array.isArray(item.history) ? item.history.filter(isObject).slice(-FINDING_LIMITS.history) : [],
    ...(isObject(item.accepted) ? { accepted: { by: "user", messageID: item.accepted.messageID ?? null, at: item.accepted.at ?? null } } : {}),
  }));
  const highest = findings.reduce((max, item) => Math.max(max, Number(item.id.slice(1))), 0);
  return { schema: 1, next: Math.max(Number.isSafeInteger(raw.next) ? raw.next : 1, highest + 1), findings };
}

const isOpen = (finding) => finding.status === "open" || finding.status === "regressed";
/** Findings that keep a review failed: open or regressed blockers the user has not accepted. */
export const openBlockers = (ledger) => normalizeLedger(ledger).findings.filter((finding) => finding.severity === "blocker" && isOpen(finding) && !finding.accepted);
export const openFindings = (ledger) => normalizeLedger(ledger).findings.filter((finding) => isOpen(finding) && !finding.accepted);

const words = (value) => new Set(String(value ?? "").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").split(" ").filter((word) => word.length > 2));
function similar(a, b) {
  const left = words(a), right = words(b);
  if (left.size === 0 || right.size === 0) return 0;
  let shared = 0;
  for (const word of left) if (right.has(word)) shared += 1;
  return shared / (left.size + right.size - shared);
}
const placeOf = (where) => String(where ?? "").toLowerCase().replace(/\s+/g, "").replace(/:(\d+)(?:[-:]\d+)*$/, "");

/** The ledger entry a finding without an id repeats: the same place and kind, or nearly the same title. */
function sameAs(ledger, finding) {
  return ledger.findings.find((known) => {
    if (finding.where && known.where && placeOf(finding.where) === placeOf(known.where) && (!finding.kind || finding.kind === known.kind)
      && similar(finding.title, known.title) >= 0.4) return true;
    return similar(finding.title, known.title) >= 0.8;
  }) ?? null;
}

const rank = (severity) => SEVERITIES.indexOf(severity);

/**
 * Merge one round's findings into the ledger. Returns the new ledger, what changed, and protocol notes where the
 * answer asked for something the rules do not allow.
 *
 * @param {object} ledger prior ledger (normalizeLedger)
 * @param {object[]} reported normalizeFindings().findings
 * @param {{round: number, reviewID: string, receipts?: object[]}} round receipts: this round's check receipts
 */
export function mergeFindings(ledger, reported, { round = null, reviewID = null, receipts = [] } = {}) {
  const next = normalizeLedger(ledger);
  next.findings = next.findings.map((finding) => ({ ...finding, evidence: [...finding.evidence], history: [...finding.history] }));
  const notes = [];
  const touched = new Set();
  const changes = [];
  const stamp = { round, reviewID };
  const receiptIDs = new Set((Array.isArray(receipts) ? receipts : []).map((receipt) => receipt?.checkID).filter((id) => typeof id === "string"));
  const record = (finding, status, note, extra = {}) => {
    finding.history = [...finding.history, { round, status, ...(note ? { note } : {}), ...extra }].slice(-FINDING_LIMITS.history);
    finding.updated = stamp;
  };

  for (const item of Array.isArray(reported) ? reported : []) {
    let known = item.id ? next.findings.find((finding) => finding.id === item.id) : null;
    if (!known && item.title) known = item.id ? null : sameAs(next, item);
    if (!known) {
      // An id the ledger does not hold is not taken from the answer. Whether the entry is recorded as a new finding
      // or dropped, one note says which.
      if (!item.title) { notes.push(`${item.id ?? "finding"}: status without a known id or a title; dropped`); continue; }
      if (item.status === "fixed" || item.status === "withdrawn") { notes.push(`"${item.title.slice(0, 80)}": a new finding cannot arrive ${item.status}; dropped`); continue; }
      if (next.findings.length >= FINDING_LIMITS.ledger) { notes.push("the findings ledger is full; a new finding was not recorded"); continue; }
      if (item.id) notes.push(`${item.id}: no such finding in the ledger; recorded as a new finding`);
      // Only proseFinding() marks an entry as prose; a reviewer's finding goes through normalizeFindings(), which
      // never carries the mark.
      const created = {
        id: `F${next.next}`, severity: item.severity ?? "major", kind: item.kind ?? "unstructured", ...(item.prose === true ? { prose: true } : {}), title: item.title,
        ...(item.text ? { text: item.text } : {}), ...(item.where ? { where: item.where } : {}), ...(item.repro ? { repro: item.repro } : {}),
        evidence: [...item.evidence], status: "open", opened: stamp, updated: stamp, history: [{ round, status: "open" }],
      };
      next.next += 1;
      next.findings.push(created);
      touched.add(created.id);
      changes.push({ id: created.id, change: "opened", severity: created.severity });
      continue;
    }

    touched.add(known.id);
    const before = known.status;
    const fresh = item.evidence.filter((ref) => !known.evidence.includes(ref));
    const verifiedFresh = fresh.some((ref) => receiptIDs.has(ref));
    // What the reviewer now knows about it, kept: a clearer place, a way to reproduce, more evidence.
    if (item.where && item.where !== known.where) known.where = item.where;
    if (item.repro && item.repro !== known.repro) known.repro = item.repro;
    if (item.text && isOpen({ status: item.status })) known.text = item.text;

    // Severity may rise freely. It falls only on evidence the ledger did not have: a lower severity is a partial
    // withdrawal, and an argument is not evidence.
    if (item.severity && item.severity !== known.severity) {
      if (rank(item.severity) < rank(known.severity)) { known.severity = item.severity; record(known, known.status, `severity raised to ${item.severity}`); changes.push({ id: known.id, change: "severity_raised", severity: item.severity }); }
      else if (fresh.length > 0) { record(known, known.status, `severity lowered to ${item.severity}${item.note ? `: ${item.note}` : ""}`, { evidence: fresh }); known.severity = item.severity; changes.push({ id: known.id, change: "severity_lowered", severity: item.severity }); }
      else notes.push(`${known.id}: severity stays ${known.severity}; lowering it to ${item.severity} needs evidence the ledger does not already hold`);
    }

    let status = item.status;
    if (status === "withdrawn" && before !== "withdrawn") {
      if (fresh.length === 0) {
        notes.push(`${known.id}: stays ${before}; a finding is withdrawn only on new evidence, and the answer cited none`);
        status = before;
      } else record(known, "withdrawn", item.note ?? "withdrawn on new evidence", { evidence: fresh, ...(verifiedFresh ? { receipt_verified: true } : {}) });
    } else if (status === "fixed" && before !== "fixed") {
      record(known, "fixed", item.note ?? null, fresh.length ? { evidence: fresh } : {});
    } else if ((status === "open" || status === "regressed") && (before === "fixed" || before === "withdrawn")) {
      // Back after it was closed: a regression, whatever the answer called it.
      status = before === "fixed" ? "regressed" : "open";
      record(known, status, item.note ?? (before === "fixed" ? "present again after it was fixed" : "reopened"), fresh.length ? { evidence: fresh } : {});
    } else if (status === "regressed" && before === "open") {
      status = "open";
    } else if (status !== before) {
      record(known, status, item.note ?? null);
    }
    known.evidence = unique([...known.evidence, ...item.evidence]).slice(-FINDING_LIMITS.evidence);
    if (status !== before) changes.push({ id: known.id, change: status, from: before });
    known.status = status;
    if (isOpen(known) && known.accepted && (before === "fixed" || before === "withdrawn")) delete known.accepted;
  }

  const silent = next.findings.filter((finding) => isOpen(finding) && !finding.accepted && !touched.has(finding.id));
  if (silent.length) notes.push(`${silent.map((finding) => finding.id).join(", ")}: not mentioned in this round's answer; ${silent.length === 1 ? "it stays" : "they stay"} open`);
  return { ledger: next, changes, notes, silent: silent.map((finding) => finding.id) };
}

/** The user accepts open findings as they are: they stop holding the review open and stay on record as accepted. */
export function acceptFindings(ledger, { ids = "all", messageID = null, at = new Date().toISOString() } = {}) {
  const next = normalizeLedger(ledger);
  const wanted = ids === "all" ? null : new Set(list(ids).map(findingID).filter(Boolean));
  const accepted = [];
  next.findings = next.findings.map((finding) => {
    if (!isOpen(finding) || finding.accepted || (wanted && !wanted.has(finding.id))) return finding;
    accepted.push(finding.id);
    return { ...finding, accepted: { by: "user", messageID, at },
      history: [...finding.history, { round: null, status: finding.status, note: "accepted by the user as it is" }].slice(-FINDING_LIMITS.history) };
  });
  return { ledger: next, accepted };
}

/**
 * A v1 answer (or a v2 answer that listed nothing) under a failing verdict still has to hold the review open: its
 * prose becomes one finding, so the next round has something to mark fixed. It is marked as prose because a later
 * answer without a findings list may close it and nothing else (see applyRound); its kind is not that mark, since
 * a structured finding given without a kind has the same one.
 */
export function proseFinding({ reason, feedback }) {
  return { id: null, severity: "blocker", kind: "unstructured", prose: true, title: text(reason, FINDING_LIMITS.title) || "changes requested (no structured finding was given)",
    ...(text(feedback, FINDING_LIMITS.text) ? { text: text(feedback, FINDING_LIMITS.text) } : {}), evidence: [], status: "open" };
}

/**
 * A refuted claim the result rests on, in an answer that leaves no open blocker: what was reported is not what was
 * delivered, so the review cannot pass on that answer. The claim becomes the blocker the reviewer did not write.
 * When the answer has its own open blocker the review fails already and the claim is in the claims list; a vague
 * claim counts as failed there and needs no finding.
 */
function refutedClaimFindings(claims, asked) {
  const out = [];
  for (const claim of claims) {
    if (claim.status !== "refuted" || claim.host_note?.startsWith("vague claim")) continue;
    const source = asked.find((item) => item.id === claim.id);
    if (!source || !LOAD_BEARING_CLAIM_KINDS.has(source.kind)) continue;
    out.push({
      id: null, kind: "claim_refuted", status: "open", evidence: [...claim.evidence], severity: "blocker",
      title: `Claim ${claim.id} is refuted: "${source.text.slice(0, 200)}"`,
      ...(claim.note ? { text: claim.note } : {}),
    });
  }
  return out;
}

/**
 * A round's two passes on the same claims: the later answer stands, except that a claim the first pass refuted is
 * not confirmed by the second without evidence the first did not have (reading the worker's account is not that).
 */
export function combineClaims(first, last) {
  const earlier = new Map((Array.isArray(first) ? first : []).map((claim) => [claim.id, claim]));
  return (Array.isArray(last) ? last : []).map((claim) => {
    const before = earlier.get(claim.id);
    if (before?.status !== "refuted" || claim.status !== "confirmed") return claim;
    if (claim.evidence.some((ref) => !before.evidence.includes(ref))) return claim;
    return { ...before, host_note: "refuted in the blind pass and confirmed in the integrity pass without new evidence: it stays refuted" };
  });
}

/**
 * One round's answer applied to the ledger: the derived verdict and everything the result carries.
 *
 * @param {object} input
 * @param {object} input.answer parseVerdict() result: {verdict, reason, feedback?, findings?, claims?, not_reviewed?, structured}
 * @param {object} input.ledger prior ledger
 * @param {object[]} [input.asked] normalizeClaims() of the request
 * @param {object[]} [input.receipts] this round's check receipts
 */
export function applyRound({ answer, ledger, asked = [], receipts = [], round = null, reviewID = null }) {
  const reviewerVerdict = answer.verdict === "pass" ? "looks_good" : answer.verdict;
  const normalized = normalizeFindings(answer.findings, { reviewerVerdict });
  const notes = [...normalized.notes];
  const settled = settleClaims(answer.claims, asked, receipts);
  notes.push(...settled.notes);
  let reported = normalized.findings;
  const prior = normalizeLedger(ledger);
  // An answer without a findings list (a v1 answer, a model that ignores the schema) cannot address findings by
  // id. Its looks_good closes what such an answer opened (the prose findings, marked when they were made) and
  // nothing a structured round recorded, whatever its kind: those stay open until an answer reports them fixed by id.
  if (answer.findings === undefined && reviewerVerdict === "looks_good") {
    reported = [...reported, ...prior.findings.filter((finding) => isOpen(finding) && finding.prose === true)
      .map((finding) => ({ id: finding.id, status: "fixed", evidence: [], note: "closed by a looks_good that listed no findings" }))];
  }
  let merged = mergeFindings(prior, reported, { round, reviewID, receipts });
  // A claim the result rests on was refuted and nothing else fails the review: the claim does.
  if (openBlockers(merged.ledger).length === 0) {
    const refuted = refutedClaimFindings(settled.claims, asked);
    if (refuted.length > 0) {
      reported = [...reported, ...refuted];
      merged = mergeFindings(prior, reported, { round, reviewID, receipts });
      notes.push(`${refuted.length === 1 ? "a refuted claim" : `${refuted.length} refuted claims`} the result rests on had no blocker of ${refuted.length === 1 ? "its" : "their"} own: recorded as ${refuted.length === 1 ? "one" : "blockers"}`);
    }
  }
  // A failing verdict that names no open finding (a v1 answer, or an empty list) still has to leave one. An answer
  // that did list open findings and called none of them a blocker is taken at its word.
  if (reviewerVerdict === "changes_requested" && openBlockers(merged.ledger).length === 0 && !reported.some(isOpen)) {
    reported = [...reported, proseFinding(answer)];
    merged = mergeFindings(prior, reported, { round, reviewID, receipts });
    notes.push("changes_requested without a structured finding: the reason and feedback were recorded as one blocker");
  }
  notes.push(...merged.notes);
  const blockers = openBlockers(merged.ledger);
  const verdict = blockers.length > 0 ? "changes_requested" : reviewerVerdict === "needs_context" ? "needs_context" : "looks_good";
  if (verdict !== reviewerVerdict) {
    notes.push(verdict === "changes_requested"
      ? `the reviewer wrote ${reviewerVerdict}, but ${blockers.map((finding) => finding.id).join(", ")} ${blockers.length === 1 ? "is an open blocker" : "are open blockers"}: the review does not pass`
      : `the reviewer wrote ${reviewerVerdict} with no open blocker: only a blocker fails a review, so the findings below are for the worker to weigh`);
  }
  const notReviewed = unique(list(answer.not_reviewed).map((item) => text(typeof item === "string" ? item : isObject(item) ? item.what ?? item.path ?? JSON.stringify(item) : "", FINDING_LIMITS.notReviewedItem)).filter(Boolean))
    .slice(0, FINDING_LIMITS.notReviewed);
  return {
    schema: VERDICT_SCHEMA,
    verdict,
    reviewerVerdict,
    ledger: merged.ledger,
    changes: merged.changes,
    silent: merged.silent,
    claims: settled.claims,
    notReviewed,
    notes,
    structured: answer.structured === true,
  };
}

// ---- Rendering ----------------------------------------------------------------------------------------------

const MARK = { blocker: "BLOCKER", major: "major", minor: "minor" };

/** One finding as text the worker, the user and the next round's reviewer all read. */
export function findingLines(finding, { detail = true } = {}) {
  const state = finding.accepted ? `${finding.status}, accepted by the user` : finding.status;
  const lines = [`${finding.id} [${MARK[finding.severity] ?? finding.severity}, ${state}] ${finding.title}${finding.where ? ` — ${finding.where}` : ""}`];
  if (!detail) return lines;
  if (finding.text) lines.push(`   ${finding.text}`);
  if (finding.repro) lines.push(`   repro: ${finding.repro}`);
  if (finding.evidence?.length) lines.push(`   evidence: ${finding.evidence.join(", ")}`);
  const last = finding.history?.at(-1);
  if (last?.note && (finding.status === "fixed" || finding.status === "withdrawn" || finding.status === "regressed")) lines.push(`   ${finding.status} in round ${last.round ?? "?"}: ${last.note}`);
  return lines;
}

/**
 * The ledger as the next round's reviewer gets it: what is open first and whole, what was closed as one line each.
 * This is all a new round carries of the earlier ones. Past closedMax closed findings, the ones closed earliest are
 * counted instead of listed, whatever their severity: a regression is likeliest where a fix is newest.
 */
export function ledgerLines(ledger, { closedMax = 20 } = {}) {
  const { findings } = normalizeLedger(ledger);
  if (findings.length === 0) return [];
  const byID = (a, b) => Number(a.id.slice(1)) - Number(b.id.slice(1));
  const order = (a, b) => rank(a.severity) - rank(b.severity) || byID(a, b);
  // The round a closed finding last changed in is the round it was closed in (or re-rated in, later). One with no
  // round on record counts as the earliest.
  const closedIn = (finding) => (Number.isFinite(finding.updated.round) ? finding.updated.round : 0);
  const open = findings.filter((finding) => isOpen(finding) && !finding.accepted).sort(order);
  const accepted = findings.filter((finding) => isOpen(finding) && finding.accepted).sort(order);
  const closed = findings.filter((finding) => !isOpen(finding));
  const listed = closed.length > closedMax
    ? closed.sort((a, b) => closedIn(a) - closedIn(b) || byID(a, b)).slice(closed.length - Math.max(0, closedMax))
    : closed;
  const lines = [];
  for (const finding of open) lines.push(...findingLines(finding));
  for (const finding of accepted) lines.push(...findingLines(finding, { detail: false }));
  for (const finding of [...listed].sort(order)) lines.push(...findingLines(finding, { detail: false }));
  if (closed.length > listed.length) lines.push(`(+${closed.length - listed.length} earlier closed findings not listed)`);
  return lines;
}

export function ledgerCounts(ledger) {
  const { findings } = normalizeLedger(ledger);
  const counts = { open: { blocker: 0, major: 0, minor: 0 }, fixed: 0, withdrawn: 0, accepted: 0, total: findings.length };
  for (const finding of findings) {
    if (isOpen(finding) && finding.accepted) counts.accepted += 1;
    else if (isOpen(finding)) counts.open[finding.severity] += 1;
    else counts[finding.status] += 1;
  }
  return counts;
}
