// The fixed part of a reviewer request, as rounds measured it.
//
// Every request a reviewer pass sends starts with the same things: the system prompt (the review protocol among it)
// and the definitions of the tools the reviewer may call. What that costs depends on the model's tokenizer and the
// host's tool list, not on the worker, so it is measured, not guessed: the first step of a pass reports its whole
// prompt, and that less the pass's own prompt is the fixed part. The next round plans its seed against the latest
// measurement for its model.

import { randomUUID } from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import { reviewerPath } from "./host-paths.js";

const FILE = "request-base.json";

/** "provider/id" of a model reference: the reasoning variant does not change what a request starts with. */
const modelKey = (model) => (typeof model === "string" && model.includes("/") ? model.split("#")[0] : null);

async function readAll(directory) {
  try {
    const parsed = JSON.parse(await fs.readFile(path.join(directory, FILE), "utf8"));
    return parsed !== null && typeof parsed === "object" && parsed.models !== null && typeof parsed.models === "object" ? parsed : { version: 1, models: {} };
  } catch {
    return { version: 1, models: {} };
  }
}

/** The latest measured fixed part of a request for `model`, in tokens, or null when no round has measured it. */
export async function readRequestBase(model, { directory = reviewerPath() } = {}) {
  const key = modelKey(model);
  if (!key) return null;
  const entry = (await readAll(directory)).models[key];
  return Number.isSafeInteger(entry?.tokens) && entry.tokens >= 0 ? entry.tokens : null;
}

// Writes in this process one after another: two first steps that end together must not interleave their
// read-modify-write and lose each other's (or every earlier) measurement.
let writes = Promise.resolve();

/** Record a measurement. Best effort: a failed write only means the next round plans with the default. */
export function writeRequestBase(model, tokens, { directory = reviewerPath() } = {}) {
  const key = modelKey(model);
  if (!key || !Number.isFinite(tokens) || tokens < 0) return Promise.resolve(false);
  const write = writes.then(async () => {
    await fs.mkdir(directory, { recursive: true, mode: 0o700 });
    const all = await readAll(directory);
    const previous = all.models[key];
    all.models[key] = { tokens: Math.round(tokens), at: new Date().toISOString(), samples: (Number.isSafeInteger(previous?.samples) ? previous.samples : 0) + 1 };
    const temporary = path.join(directory, `.${FILE}.${process.pid}.${randomUUID()}.tmp`);
    try {
      await fs.writeFile(temporary, JSON.stringify(all, null, 2), { mode: 0o600, flag: "wx" });
      await fs.rename(temporary, path.join(directory, FILE));
    } catch (error) {
      await fs.rm(temporary, { force: true }).catch(() => {});
      throw error;
    }
    return true;
  }).catch(() => false);
  writes = write;
  return write;
}
