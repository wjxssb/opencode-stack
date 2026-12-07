// Reviewer execution timeline (R5.3.4).
//
// Builds the CHRONOLOGICAL event stream of one review round from the
// reviewer session's host-visible transcript: the OpenCode session message
// list already preserves the real execution order (assistant messages in
// sequence, content parts in execution order within each message). The UI
// must never reconstruct that order from aggregated reasoning/tool arrays.
//
// Output shape (bounded only by explicit markers, never silently):
//   [
//     {seq, type: "reasoning", text},
//     {seq, type: "tool", callID, tool, status, input, output, error},
//     {seq, type: "text", text},          // reviewer's visible final text
//     {seq, type: "truncated", note},     // explicit bound marker
//   ]
//
// The `REVIEW_VERDICT: {...}` protocol line is stripped from text events —
// it is parsed into the verdict and never shown as transcript content.

const VERDICT_LINE = /REVIEW_VERDICT:\s*\{.*\}\s*$/;

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function firstStringOf(obj, keys) {
  if (!isPlainObject(obj)) return null;
  for (const key of keys) {
    const value = obj[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return null;
}

function timeCreatedOf(message) {
  if (!isPlainObject(message)) return undefined;
  if (isPlainObject(message.time)) return message.time.created;
  return undefined;
}

function contentTextOf(content) {
  if (!Array.isArray(content)) return "";
  return content
    .map((item) =>
      isPlainObject(item) && item.type === "text" && typeof item.text === "string" ? item.text : "",
    )
    .filter((text) => text.length > 0)
    .join("\n");
}

/** Strip the structured verdict protocol line from visible text. */
export function stripVerdictLine(text) {
  if (typeof text !== "string") return "";
  return text
    .split("\n")
    .filter((line) => !VERDICT_LINE.test(line.trim()))
    .join("\n")
    .replace(/\n{3,}$/, "\n")
    .trim();
}

/**
 * Build the ordered review-round timeline from reviewer session messages.
 *
 * @param {unknown[]} messages host-visible reviewer session messages
 *   (v2.session.context shape: assistant messages with ordered content parts)
 * @param {object} [options]
 * @param {number | string | undefined} [options.since] round start boundary
 *   (epoch ms or ISO string); assistant messages created BEFORE this instant
 *   belong to earlier rounds and are excluded
 * @param {number} [options.maxEvents] hard event bound (default 400); overflow
 *   is recorded as an explicit truncated marker, never dropped silently
 * @returns {Array<object>} chronological timeline events
 */
export function buildReviewerTimeline(messages, { since, maxEvents = 400 } = {}) {
  if (!Array.isArray(messages)) return [];
  const sinceMs =
    typeof since === "number"
      ? since
      : typeof since === "string" && since.length > 0
        ? Number.isFinite(Date.parse(since))
          ? Date.parse(since)
          : undefined
        : undefined;

  const timeline = [];
  let truncated = false;
  for (const message of messages) {
    if (!isPlainObject(message)) continue;
    if (message.type !== "assistant") continue;
    const created = timeCreatedOf(message);
    if (sinceMs !== undefined && typeof created === "number" && created < sinceMs - 1500) continue;

    const content = Array.isArray(message.content) ? message.content : [];
    for (const part of content) {
      if (!isPlainObject(part)) continue;
      if (timeline.length >= maxEvents) {
        truncated = true;
        break;
      }
      const type = part.type;
      if (type === "reasoning") {
        const text = typeof part.text === "string" ? part.text.trim() : "";
        if (!text) continue;
        timeline.push({ seq: timeline.length, type: "reasoning", text });
        continue;
      }
      if (type === "tool") {
        const state = isPlainObject(part.state) ? part.state : {};
        const error = isPlainObject(state.error) ? state.error.message : state.error;
        timeline.push({
          seq: timeline.length,
          type: "tool",
          callID: firstStringOf(part, ["id", "callID", "toolCallID"]),
          tool: typeof part.name === "string" ? part.name : "(tool)",
          status: typeof state.status === "string" ? state.status : "completed",
          input: state.input ?? null,
          output: contentTextOf(state.content),
          error: typeof error === "string" ? error : undefined,
        });
        continue;
      }
      if (type === "text") {
        const text = stripVerdictLine(typeof part.text === "string" ? part.text : "");
        if (!text) continue;
        timeline.push({ seq: timeline.length, type: "text", text });
      }
    }
    if (truncated) break;
  }
  if (truncated) {
    timeline.push({
      seq: timeline.length,
      type: "truncated",
      note: `timeline bounded at ${maxEvents} events; the reviewer session holds the full history`,
    });
  }
  return timeline;
}

/**
 * Transport bounding for the timeline that travels inside tool-result
 * metadata (R5.3.4 §28): the reviewer SESSION remains the complete
 * authority; the projection carries a bounded but faithful copy so the
 * tool result stays well under host message limits. Every bound is marked
 * explicitly inside the event.
 *
 * @param {Array<object>} timeline full timeline (from buildReviewerTimeline)
 * @param {object} [options]
 * @param {number} [options.maxEvents] default 80
 * @param {number} [options.maxTextChars] per reasoning/text event, default 4000
 * @param {number} [options.maxOutputChars] per tool output, default 3000
 * @returns {Array<object>} bounded copy (input never mutated)
 */
export function capTimelineForTransport(timeline, { maxEvents = 80, maxTextChars = 4000, maxOutputChars = 3000 } = {}) {
  if (!Array.isArray(timeline)) return [];
  const out = [];
  let bounded = false;
  for (const event of timeline) {
    if (out.length >= maxEvents) {
      bounded = true;
      break;
    }
    if (!event || typeof event !== "object") continue;
    const copy = { ...event };
    if ((event.type === "reasoning" || event.type === "text") && typeof event.text === "string" && event.text.length > maxTextChars) {
      copy.text = `${event.text.slice(0, maxTextChars)}\n[transport-truncated: full text in reviewer session ${event.text.length} chars]`;
      bounded = true;
    }
    if (event.type === "tool" && typeof event.output === "string" && event.output.length > maxOutputChars) {
      copy.output = `${event.output.slice(0, maxOutputChars)}\n[transport-truncated: full output in reviewer session ${event.output.length} chars]`;
      bounded = true;
    }
    out.push(copy);
  }
  if (bounded && (out.length === 0 || out[out.length - 1].type !== "truncated")) {
    out.push({
      seq: out.length,
      type: "truncated",
      note: "timeline bounded for tool-result transport; the reviewer session holds the full history",
    });
  }
  return out;
}

/**
 * Normalize older aggregated projections (reasoning/tools arrays) into a
 * minimal degraded timeline: reasoning first, then tools — explicitly marked
 * as reordered so the UI can label it honestly when the real event stream is
 * unavailable.
 *
 * @param {object} input {reasoning?, tools?}
 * @returns {Array<object>} timeline with a leading "reordered" marker
 */
export function timelineFromAggregates({ reasoning, tools } = {}) {
  const events = [];
  const reasoningText = typeof reasoning === "string" ? reasoning.trim() : "";
  if (reasoningText) events.push({ seq: events.length, type: "reasoning", text: reasoningText });
  for (const tool of Array.isArray(tools) ? tools : []) {
    const entry = isPlainObject(tool) ? tool : {};
    const state = isPlainObject(entry.state) ? entry.state : {};
    events.push({
      seq: events.length,
      type: "tool",
      callID: null,
      tool: typeof entry.name === "string" ? entry.name : typeof entry.tool === "string" ? entry.tool : "(tool)",
      status: typeof state.status === "string" ? state.status : "completed",
      input: state.input ?? entry.input ?? null,
      output: contentTextOf(state.content),
      error: typeof state.error === "string" ? state.error : undefined,
    });
  }
  if (events.length > 0) {
    events.unshift({
      seq: 0,
      type: "note",
      note: "order reconstructed from aggregates; live event stream was unavailable for this round",
    });
    events.forEach((event, index) => (event.seq = index));
  }
  return events;
}
