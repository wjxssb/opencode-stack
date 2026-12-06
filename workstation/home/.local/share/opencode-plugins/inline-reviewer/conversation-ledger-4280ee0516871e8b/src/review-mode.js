// Reviewer v3.4: who starts a review. The user (2026-11-12, after a day of reviews the agent started): "算了，还是改成
// 人手动/review开启吧，别自动了" — a review runs only when the user asks for it in their own message (the /review command
// or plain words such as "review this"), never on the agent's initiative. "manual" (the default) does that: the tool is
// offered to the model only in such a turn, refuses any other call with a notice that costs nothing, and the worker is
// never told to request one. "agent" (review.invocation: "agent") is the agent's judgement, with the guidance of index.js.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// The module's own default is the agent's judgement; the plugin (index.js createPlugin) sets "manual" unless configured.
let invocation = "agent";
// What the /review command's template begins with once Core expands it (commands/review.md); the user's own copy is
// read at start, this default stands when it cannot be.
const DEFAULT_MARKERS = Object.freeze(["Invoke the native `review` tool for an independent review"]);
let markers = [...DEFAULT_MARKERS];

export function setReviewInvocation(value) { invocation = value === "manual" ? "manual" : "agent"; return invocation; }
export function reviewInvocation() { return invocation; }
export function manualReview() { return invocation === "manual"; }

/** The first line of the user's /review template, before its $ARGUMENTS, as a marker of a /review turn. */
export function loadReviewCommandMarkers({ configDir = process.env.OPENCODE_CONFIG_DIR || path.join(os.homedir(), ".config/opencode") } = {}) {
  const found = [...DEFAULT_MARKERS];
  try {
    const text = fs.readFileSync(path.join(configDir, "commands/review.md"), "utf8");
    const body = text.replace(/^---[\s\S]*?\n---\s*\n/, "");
    const first = body.split("\n").map((line) => line.trim()).find(Boolean) ?? "";
    const head = first.split("$ARGUMENTS")[0].trim().slice(0, 120);
    if (head.length >= 24) found.push(head);
  } catch { /* the default marker stands */ }
  markers = [...new Set(found)];
  return markers;
}

/** Whether a user message's text is the /review command (expanded or as typed) or a plain request for a review. */
export function isReviewCommandTurn(text, plainRequest = () => false) {
  const value = typeof text === "string" ? text.trim() : "";
  if (!value) return false;
  if (/^\/review(\s+[\s\S]*)?$/i.test(value)) return true;
  const lower = value.toLowerCase();
  if (markers.some((marker) => lower.startsWith(marker.toLowerCase()))) return true;
  return plainRequest(value);
}

// v3.5: a deep review is the user's to ask for, in their /review: "deep", "thorough", "in depth", "仔细", "深度", "深入",
// "彻底". Only the user's own words count: what follows the template's "User scope or concerns:" when Core expanded the
// command, else the message.
const DEEP = /(^|[^a-z])(deep|deeply|thorough|thoroughly|in[- ]depth)([^a-z]|$)|仔细|深度|深入|彻底/i;
export function isDeepRequest(text) {
  const value = typeof text === "string" ? text : "";
  const parts = value.split(/User scope or concerns:/i);
  return DEEP.test(parts.length > 1 ? parts.slice(1).join(" ") : value);
}

// The sentences that tell the worker to ask for another review, as a manual review says them instead.
const AGAIN = /\b(then )?(invoke|request) (a )?review again( once)?( for the current state)?/gi;
const WHEN_ASKED = /request review when they ask for it/gi;

/** A worker-facing text in this mode: in manual mode nothing in it tells the worker to request a review. */
export function forWorker(text) {
  if (invocation !== "manual" || typeof text !== "string") return text;
  return text
    .replace(WHEN_ASKED, "they run /review when they want it")
    .replace(AGAIN, (match, then) => {
      const words = `${then ? "then " : ""}tell the user what changed (they run /review to check again)`;
      return match[0] === match[0].toUpperCase() && match[0] !== match[0].toLowerCase() ? words[0].toUpperCase() + words.slice(1) : words;
    });
}

/** The notice a review call outside a /review turn gets in manual mode. */
export const MANUAL_NOTICE = "Not run: review runs only when the user asks for it (the /review command). Nothing was reviewed and nothing is owed for it: carry on with the task, and do not tell the user the work was reviewed.";
