// What the files a worker points at are, said from the files themselves.
//
// A reviewer handed a path knew nothing about it: a recording and its sheet looked alike, a video had no length,
// and the record a tool leaves beside its output (the sandbox's watch.json) was found only by listing the folder
// and then misread: its writing time was taken for the recording's start (2026-11-10). This module reads, for
// each path the worker named, the header that says what it is and how large, and the record beside it when the
// producing tool leaves one, so the pack can say it once instead of the reviewer rediscovering it.
//
// Boundary rules:
//   - READ-ONLY and bounded: a header read per file (never the whole file), a fixed number of files, no probe
//     processes. A file that cannot be read is listed as such; nothing is guessed.
//   - Only paths the worker's own material names, and never a credential-bearing path.
//   - A record is the producing tool's word about its own output. It is rendered as that, not as a finding.

import fsp from "node:fs/promises";
import path from "node:path";
import { isSensitivePath } from "./permissions.js";

export const EVIDENCE_FILES_MAX = 40;
export const EVIDENCE_CANDIDATES_MAX = 240;
const HEAD_BYTES = 256 * 1024;
const TAIL_BYTES = 1024 * 1024;
const RECORD_BYTES = 256 * 1024;
const NEXT_CHARS = 900;

const KIND_BY_EXTENSION = Object.fromEntries(Object.entries({
  image: "png jpg jpeg webp gif bmp tif tiff svg avif heic ico",
  video: "mp4 mov mkv webm avi m4v",
  audio: "wav mp3 flac ogg opus m4a aac",
  document: "pdf docx doc odt rtf pptx ppt odp xlsx xls ods csv md txt html htm epub tex",
  model: "blend glb gltf fbx obj stl usd usda usdc usdz ply dae 3mf abc",
  text: "json jsonl log srt vtt yaml yml toml xml",
}).flatMap(([kind, list]) => list.split(" ").map((extension) => [extension, kind])));

/** The kind a path's extension says, before any byte is read. */
export function kindOfPath(file) {
  return KIND_BY_EXTENSION[path.extname(String(file)).slice(1).toLowerCase()] ?? "file";
}

const PATH_IN_TEXT = /(?<![\w.:/~-])\/(?:[^\s"'`<>()[\]{},;:|⇒，。；：、（）「」]+\/)+[^\s"'`<>()[\]{},;:|⇒，。；：、（）「」]+/g;

/** Absolute paths named in strings, in the order first seen. Whether each exists is for the caller's stat to say. */
export function pathsIn(...values) {
  const found = new Set();
  const visit = (value) => {
    if (found.size >= EVIDENCE_CANDIDATES_MAX) return;
    if (typeof value === "string") {
      if (value.length > 400000 || value.startsWith("data:")) return;
      for (const match of value.matchAll(PATH_IN_TEXT)) {
        const clean = match[0].replace(/[.,!?…]+$/, "");
        if (clean.length > 1 && clean.length < 1024) found.add(clean);
        if (found.size >= EVIDENCE_CANDIDATES_MAX) return;
      }
    } else if (Array.isArray(value)) value.forEach(visit);
    else if (value !== null && typeof value === "object") Object.values(value).forEach(visit);
  };
  values.forEach(visit);
  return [...found];
}

/**
 * The archive file behind each `media:<hex>` handle, by one listing of the archive: {handle: path}. The host names
 * an archived original by the sha256 its handle abbreviates.
 */
export async function resolveHandles(handles, archiveDirectory) {
  const wanted = [...new Set((Array.isArray(handles) ? handles : []).map((handle) => /^media:([0-9a-f]{12,64})$/.exec(String(handle))?.[1]).filter(Boolean))];
  if (wanted.length === 0 || typeof archiveDirectory !== "string") return {};
  let names;
  try { names = await fsp.readdir(archiveDirectory); } catch { return {}; }
  const found = {};
  for (const hex of wanted) {
    const name = names.find((entry) => entry.startsWith(hex));
    if (name) found[`media:${hex}`] = path.join(archiveDirectory, name);
  }
  return found;
}

async function readSlice(handle, position, length) {
  const buffer = Buffer.alloc(length);
  const { bytesRead } = await handle.read(buffer, 0, length, position);
  return buffer.subarray(0, bytesRead);
}

const seconds = (value) => `${Math.round(value * 10) / 10} s`;

function imageFacts(head) {
  if (head.length >= 24 && head.readUInt32BE(0) === 0x89504e47) return { dims: [head.readUInt32BE(16), head.readUInt32BE(20)] };
  if (head.length >= 10 && head.subarray(0, 3).toString("latin1") === "GIF") return { dims: [head.readUInt16LE(6), head.readUInt16LE(8)] };
  if (head.length >= 4 && head[0] === 0xff && head[1] === 0xd8) {
    // The frame header (SOFn) carries the size; DHT, JPG and DAC share its marker range and do not.
    for (let i = 2; i + 9 < head.length;) {
      if (head[i] !== 0xff) { i += 1; continue; }
      const marker = head[i + 1];
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) return { dims: [head.readUInt16BE(i + 7), head.readUInt16BE(i + 5)] };
      if (marker === 0xd8 || (marker >= 0xd0 && marker <= 0xd7) || marker === 0x01 || marker === 0xff) { i += 2; continue; }
      i += 2 + head.readUInt16BE(i + 2);
    }
  }
  return {};
}

function wavFacts(head, size) {
  if (head.length < 12 || head.subarray(0, 4).toString("latin1") !== "RIFF" || head.subarray(8, 12).toString("latin1") !== "WAVE") return {};
  let rate = null, channels = null, hertz = null;
  for (let i = 12; i + 8 <= head.length;) {
    const id = head.subarray(i, i + 4).toString("latin1"), length = head.readUInt32LE(i + 4);
    if (id === "fmt " && i + 20 <= head.length) { channels = head.readUInt16LE(i + 10); hertz = head.readUInt32LE(i + 12); rate = head.readUInt32LE(i + 16); }
    if (id === "data") {
      // A recorder that never went back to write the length leaves 0 or all ones: the file's own size says it then.
      const bytes = length === 0 || length === 0xffffffff || i + 8 + length > size ? size - i - 8 : length;
      return rate ? { duration: bytes / rate, detail: `${channels === 1 ? "mono" : channels === 2 ? "stereo" : `${channels} channels`} ${hertz} Hz` } : {};
    }
    i += 8 + length + (length % 2);
  }
  return {};
}

function mp4Facts(...windows) {
  const out = {};
  for (const window of windows) {
    if (out.duration === undefined) {
      const at = window.indexOf("mvhd", 0, "latin1");
      if (at !== -1 && at + 32 < window.length) {
        const wide = window[at + 4] === 1, base = at + 8 + (wide ? 16 : 8);
        const scale = window.readUInt32BE(base);
        const length = wide ? Number(window.readBigUInt64BE(base + 4)) : window.readUInt32BE(base + 4);
        if (scale > 0 && Number.isFinite(length)) out.duration = length / scale;
      }
    }
    if (out.dims === undefined) {
      for (let at = window.indexOf("tkhd", 0, "latin1"); at !== -1; at = window.indexOf("tkhd", at + 4, "latin1")) {
        const base = at + 4 + (window[at + 4] === 1 ? 88 : 76);
        if (base + 8 > window.length) break;
        const width = window.readUInt32BE(base) >>> 16, height = window.readUInt32BE(base + 4) >>> 16;
        if (width > 0 && height > 0) { out.dims = [width, height]; break; }
      }
    }
  }
  return out;
}

function pdfFacts(head, tail, whole) {
  if (head.subarray(0, 5).toString("latin1") !== "%PDF-") return {};
  const version = `PDF ${head.subarray(5, 8).toString("latin1").trim()}`;
  const text = (whole ? [tail] : [head, tail]).map((window) => window.toString("latin1"));
  // Read whole, every page is an object of its own to count; read in part, only the page tree's root says how many.
  // Compressed object streams hide both, and then only a reader can count.
  const pages = whole ? (text[0].match(/\/Type\s*\/Page(?![s\w])/g) ?? []).length
    : Math.max(0, ...text.flatMap((part) => [...part.matchAll(/\/Type\s*\/Pages\b[^>]{0,4000}?\/Count\s+(\d+)/g)].map((match) => Number(match[1]))));
  return { detail: pages > 0 ? `${version}, ${pages} page${pages === 1 ? "" : "s"} by its page ${whole ? "objects" : "tree"}` : `${version}, page count not readable from the file itself (document_inspect counts)` };
}

function zipFacts(extension, tail) {
  const names = tail.toString("latin1");
  const count = (pattern) => new Set(names.match(pattern) ?? []).size;
  if (extension === "pptx") { const slides = count(/ppt\/slides\/slide\d+\.xml/g); return slides ? { detail: `${slides} slide${slides === 1 ? "" : "s"}` } : {}; }
  if (extension === "xlsx") { const sheets = count(/xl\/worksheets\/sheet\d+\.xml/g); return sheets ? { detail: `${sheets} sheet${sheets === 1 ? "" : "s"}` } : {}; }
  return {};
}

function modelFacts(extension, head) {
  if (extension === "blend") {
    const text = head.subarray(0, 24).toString("latin1");
    if (text.startsWith("BLENDER")) {
      const version = /[vV](\d{3,4})/.exec(text)?.[1];
      return { detail: version ? `Blender file, written by ${Number(version.slice(0, -2))}.${Number(version.slice(-2))}` : "Blender file" };
    }
    if ((head[0] === 0x28 && head[1] === 0xb5 && head[2] === 0x2f && head[3] === 0xfd) || (head[0] === 0x1f && head[1] === 0x8b)) return { detail: "Blender file, compressed" };
    return { detail: "named .blend, without a Blender header" };
  }
  if (extension === "glb" && head.subarray(0, 4).toString("latin1") === "glTF") return { detail: `binary glTF ${head.readUInt32LE(4)}` };
  return {};
}

/**
 * One path, from its own bytes: {path, exists, kind, bytes, modified, dims?, duration?, detail?}. A folder is
 * {kind: "folder", entries}. Nothing here follows a credential path or reads past a header.
 */
export async function describeFile(file) {
  if (isSensitivePath(file)) return { path: file, exists: null, kind: "withheld", note: "a credential-bearing path: not opened" };
  let handle;
  try {
    const stat = await fsp.stat(file);
    if (stat.isDirectory()) {
      const names = await fsp.readdir(file);
      return { path: file, exists: true, kind: "folder", entries: names.length, modified: stat.mtime.toISOString().replace(/\.\d+Z$/, "Z") };
    }
    if (!stat.isFile()) return { path: file, exists: true, kind: "file", note: "not a regular file" };
    const extension = path.extname(file).slice(1).toLowerCase();
    const kind = kindOfPath(file);
    const base = { path: file, exists: true, kind, bytes: stat.size, modified: stat.mtime.toISOString().replace(/\.\d+Z$/, "Z") };
    if (!["image", "video", "audio", "document", "model"].includes(kind) || stat.size === 0) return base;
    handle = await fsp.open(file, "r");
    const head = await readSlice(handle, 0, Math.min(HEAD_BYTES, stat.size));
    const tailed = ["mp4", "mov", "m4v", "m4a", "pdf", "pptx", "xlsx"].includes(extension) && stat.size > HEAD_BYTES;
    const tail = tailed ? await readSlice(handle, Math.max(0, stat.size - TAIL_BYTES), Math.min(TAIL_BYTES, stat.size)) : head;
    const facts = kind === "image" ? imageFacts(head)
      : extension === "wav" ? wavFacts(head, stat.size)
      : ["mp4", "mov", "m4v", "m4a"].includes(extension) ? mp4Facts(head, tail)
      : extension === "pdf" ? pdfFacts(head, tail, !tailed || stat.size <= TAIL_BYTES)
      : ["pptx", "xlsx"].includes(extension) ? zipFacts(extension, tail)
      : kind === "model" ? modelFacts(extension, head) : {};
    return { ...base, ...facts };
  } catch (error) {
    return { path: file, exists: false, kind: kindOfPath(file), note: error?.code === "ENOENT" ? "no such file now" : `not readable (${error?.code ?? "error"})` };
  } finally { await handle?.close().catch(() => {}); }
}

// ---- Records a producing tool leaves beside its output ----------------------------------------------------

const RECORDING_SCHEMA = /^opencode-visual-sandbox\/recording\/(\d+)$/;
const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const span = (pair) => (Array.isArray(pair) && pair.length === 2 && pair.every((n) => typeof n === "number") ? `${pair[0]} to ${pair[1]} s` : null);
const spans = (value) => (Array.isArray(value) ? (Array.isArray(value[0]) ? value : [value]).map(span).filter(Boolean).join(", ") : "");
const stamp = (epochSeconds) => new Date(epochSeconds * 1000).toISOString().replace(/\.\d+Z$/, "Z");
const oneLine = (text, max) => { const flat = String(text).replace(/\s+/g, " ").trim(); return flat.length > max ? `${flat.slice(0, max)}… (+${flat.length - max} characters in the record)` : flat; };

/**
 * A screen recording's own record (the visual sandbox's watch.json), or null when the folder has none. Schema 2
 * holds when the recording ran by the clock, the answer the watching agent was given word for word, each file and
 * every closer look since; the older kind holds only an id, a length and the time the record was written.
 */
export async function readRecording(folder) {
  const file = path.join(folder, "watch.json");
  let handle;
  try {
    const stat = await fsp.stat(file);
    if (!stat.isFile() || stat.size > RECORD_BYTES) return null;
    handle = await fsp.open(file, "r");
    const record = JSON.parse((await readSlice(handle, 0, stat.size)).toString("utf8"));
    if (!isObject(record) || typeof record.seconds !== "number" || typeof record.id !== "string") return null;
    const version = typeof record.schema === "string" ? Number(RECORDING_SCHEMA.exec(record.schema)?.[1] ?? NaN) : 1;
    if (!Number.isFinite(version)) return null;
    return { folder, file, version, record };
  } catch { return null; } finally { await handle?.close().catch(() => {}); }
}

/** A recording's record as pack lines: what it holds, what it does not, and how to look closer without harm. */
export function recordingLines({ folder, file, version, record, journal = null }) {
  const size = Array.isArray(record.size) ? `, ${record.size.join("×")}` : "";
  const lines = [];
  // The agent screen's journal is the host's record of the same recording: when it ended, and who held the screen during it
  const byJournal = journal && typeof journal.to === "number" ? [
    `  - by the agent screen's journal (host record): it ran ${stamp(journal.from)} to ${stamp(journal.to)}.`
      + (journal.holds.length ? ` THE USER HELD THE SCREEN during it: ${journal.holds.map((hold) => `second ${hold.from} to ${hold.to === null ? "its end" : hold.to}`).join(", ")}. What is on screen in and after those seconds may be the user's doing (a page scrolled, a window moved): look at those frames.` : " No one else held the screen during it."),
  ] : [];
  if (version < 2) {
    const written = typeof record.at === "number" ? new Date(record.at * 1000).toISOString().replace(/\.\d+Z$/, "Z") : null;
    lines.push(
      `Recording ${record.id} · ${folder} · record ${path.basename(file)} of the older kind (no answer kept)`,
      `  - length ${seconds(record.seconds)}${size}; ended: ${record.stopped ?? "not said"}${written ? `; record written ${written}, which is about when the recording ENDED, not when it began` : ""}`,
      ...byJournal,
      "  - not in this record: when the recording began, which part of the video it holds, what the watching agent was told to do next, and anything the user did meanwhile. Establish them from the frames (the player's own clock at the first and last seconds) and the worker's transcript; do not take them from the worker's prose.",
      "  - to look closer, cut frames from screen.mp4 with visual_observe: on the sandbox version that wrote this kind of record, sandbox_watch {recording_id} writes its new sheet and transcript over the first ones.",
    );
    return lines;
  }
  const answer = isObject(record.answer) ? record.answer : {};
  const told = isObject(answer.recording) ? answer.recording : {};
  const picture = isObject(answer.picture) ? answer.picture : {};
  const bar = isObject(picture.player_bar) ? picture.player_bar : null;
  lines.push(
    `Recording ${record.id} · ${folder} · record ${path.basename(file)} (${record.schema}; the sandbox's own account, written when the watch ended)`,
    `  - ran ${record.started_at ?? "?"} to ${record.ended_at ?? "?"} (${seconds(record.seconds)}${size}); ended: ${record.stopped ?? told.stopped ?? "not said"}; answer status: ${answer.status ?? "not said"}. Seconds below count from the first frame.`,
  );
  lines.push(...byJournal);
  if (bar) {
    const seen = spans(bar.recording_seconds), video = spans(bar.video_seconds), unseen = spans(bar.not_seen_seconds);
    lines.push(`  - place in the video, read from the player's progress bar: recording ${seen || "?"}${video ? ` shows video ${video}${typeof bar.within_seconds === "number" ? ` (give or take ${bar.within_seconds} s)` : ""}` : " (the bar was seen, the place in the video was not read)"}.${unseen ? ` The bar was NOT in view during recording ${unseen}: what was on screen then, and where in the video those seconds lie, the record does not say. Look at those frames before accepting a claim about them.` : ""}`);
  } else {
    lines.push("  - place in the video: no progress bar was read, so the record does not say which part of the video these seconds hold. Read the player's clock from the frames.");
  }
  const before = isObject(told.unwatched_before) ? told.unwatched_before : null;
  if (before) lines.push(`  - not recorded before it: ${before.seconds ?? "?"} s${before.since_recording ? ` since recording ${before.since_recording}` : ""}${span(before.video_seconds) ? `, video ${span(before.video_seconds)}` : ""}.`);
  for (const key of ["interrupted", "began_before_call", "windows_changed", "changed_around_the_picture", "playing_at_the_end"]) {
    if (told[key] !== undefined && told[key] !== null && told[key] !== false) lines.push(`  - ${key.replaceAll("_", " ")}: ${oneLine(typeof told[key] === "string" ? told[key] : JSON.stringify(told[key]), 300)}`);
  }
  if (isObject(answer.user_control)) lines.push(`  - the user took control during or after it: ${oneLine(JSON.stringify(answer.user_control), 500)}`);
  const sound = isObject(answer.sound) ? answer.sound : null;
  if (sound) lines.push(`  - sound: ${sound.recorded === false ? "not recorded" : sound.heard === false ? "recorded, silent throughout" : "recorded, with sound in it"}`);
  if (typeof answer.next === "string" && answer.next.trim()) lines.push(`  - what the watching agent was told to do next (its script may have dropped this): "${oneLine(answer.next, NEXT_CHARS)}"`);
  const files = Array.isArray(record.files) ? record.files.filter(isObject) : [];
  if (files.length) lines.push(`  - files: ${files.map((entry) => `${entry.name} (${entry.kind}, ${entry.bytes} bytes${entry.what ? `: ${oneLine(entry.what, 110)}` : ""})`).join("; ")}`);
  const looks = Array.isArray(record.looks) ? record.looks.filter(isObject) : [];
  if (looks.length > 1) lines.push(`  - closer looks since the first answer: ${looks.slice(1).map((look) => `look ${look.n} at ${look.at ?? "?"} of ${span(look.part) ?? "?"}${look.sheet ? ` (${path.basename(look.sheet)})` : ""}`).join("; ")}`);
  lines.push(`  - to look closer: sandbox_watch {recording_id: "${record.id}", from_seconds, to_seconds} inside execute cuts new frames and words from this recording into new files; nothing is replayed and no screen is touched. visual_observe on screen.mp4 does the same without the sandbox.`);
  return lines;
}

/**
 * The files and recordings behind the worker's claims: `named` are paths the worker asked the reviewer to open
 * (listed even when missing), `mentioned` any other path its material carries (listed only when it exists).
 * Returns {files, recordings, omitted}; recordings are found by the record beside any listed file.
 */
export async function collectEvidenceFiles({ named = [], mentioned = [], handles = {}, pins = [], journal = [], limit = EVIDENCE_FILES_MAX } = {}) {
  // A handle names bytes: the archive's copy (handles) and the path the host pinned to it (pins) are one file to look at
  const wanted = new Map(), handleOf = new Map([
    ...pins.filter((pin) => Array.isArray(pin) && typeof pin[0] === "string").map(([file, handle]) => [path.normalize(file), handle]),
    ...Object.entries(handles).map(([handle, file]) => [path.normalize(file), handle]),
  ]);
  for (const file of named) if (typeof file === "string" && path.isAbsolute(file)) wanted.set(path.normalize(file), true);
  for (const file of mentioned) if (typeof file === "string" && path.isAbsolute(file) && !wanted.has(path.normalize(file))) wanted.set(path.normalize(file), false);
  const found = [], folders = new Set();
  for (const [file, asked] of [...wanted].slice(0, EVIDENCE_CANDIDATES_MAX)) {
    const fact = await describeFile(file);
    if (fact.exists === false && !asked) continue;
    if (fact.kind === "folder") folders.add(file);
    else if (fact.exists) folders.add(path.dirname(file));
    found.push({ ...fact, asked, ...(handleOf.has(file) ? { handle: handleOf.get(file) } : {}) });
  }
  // What the worker asked to have opened first, then what a claim most often rests on
  const weight = (fact) => (fact.asked ? 0 : 10) + Math.max(0, ["video", "audio", "document", "model", "image"].indexOf(fact.kind) + 1 || 6);
  const byHandle = new Map(), files = [];
  for (const { fact } of found.map((fact, index) => ({ fact, index })).sort((a, b) => weight(a.fact) - weight(b.fact) || a.index - b.index)) {
    const first = fact.handle ? byHandle.get(fact.handle) : null;
    if (first) { first.also = [...(first.also ?? []), fact.path]; continue; }
    if (fact.handle) byHandle.set(fact.handle, fact);
    files.push(fact);
  }
  const events = (Array.isArray(journal) ? journal : []).filter((event) => event && typeof event.t === "number");
  const recordings = [];
  for (const folder of folders) {
    const recording = await readRecording(folder);
    if (!recording) continue;
    const ended = events.find((event) => event.kind === "watch" && event.data?.recording === recording.record.id && typeof event.data.seconds === "number");
    if (ended) {
      const from = ended.t - ended.data.seconds, holds = [];
      for (const event of events) {
        if (event.kind !== "control" || event.t < from || event.t > ended.t) continue;
        if (event.data?.mode === "human") holds.push({ from: Math.round(event.t - from), to: null });
        else if (holds.length && holds.at(-1).to === null) holds.at(-1).to = Math.round(event.t - from);
      }
      recording.journal = { from, to: ended.t, holds };
    }
    recordings.push(recording);
  }
  return { files: files.slice(0, limit), recordings, omitted: Math.max(0, files.length - limit) };
}

const megabytes = (bytes) => (bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} bytes`);

/** One line per file: kind first, then what its header says, then where it is. */
export function fileLine(fact) {
  const parts = [fact.kind];
  if (typeof fact.bytes === "number") parts.push(megabytes(fact.bytes));
  if (typeof fact.duration === "number") parts.push(seconds(fact.duration));
  if (Array.isArray(fact.dims)) parts.push(fact.dims.join("×"));
  if (fact.detail) parts.push(fact.detail);
  if (typeof fact.entries === "number") parts.push(`${fact.entries} entries`);
  if (fact.note) parts.push(fact.note);
  if (fact.modified) parts.push(`modified ${fact.modified}`);
  // v3.2: a file Core wrote for a tool answer too long to show is raw output: the claims say which lines matter.
  const raw = typeof fact.path === "string" && /\/(?:tool-output\/tool_[A-Za-z0-9]+|shell\/[0-9a-f]+\/sh_[A-Za-z0-9]+\.out)$/.test(fact.path);
  parts.push(fact.path + (fact.handle ? ` (${fact.handle})` : "") + (fact.asked ? (raw ? " (raw tool output the worker cites: read the lines a claim needs)" : " (the worker asks you to open this)") : ""));
  if (Array.isArray(fact.also) && fact.also.length) parts.push(`archived from ${fact.also.join(", ")} (a path may have been written again since; the handle is the bytes)`);
  return parts.join(" · ");
}

/** Which kinds of thing the review rests on, for the steps the prompt gives: of the files listed and the claims' words. */
export function evidenceKinds({ files = [], recordings = [] } = {}, indexLines = []) {
  const kinds = new Set(files.filter((fact) => fact.exists !== false).map((fact) => fact.kind));
  if (recordings.length) kinds.add("recording").add("video").add("audio");
  for (const line of indexLines) {
    const kind = /^(image|video|audio|pdf) · /.exec(String(line))?.[1];
    if (kind) kinds.add(kind === "pdf" ? "document" : kind);
  }
  for (const kind of ["folder", "file", "text", "withheld"]) kinds.delete(kind);
  return [...kinds].sort();
}
