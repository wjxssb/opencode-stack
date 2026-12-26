// Runtime Review Controls (R3).
//
// Per SPEC_AMENDMENT.md §13, the everyday surface is exactly two controls —
//
//   Review ON/OFF
//   Reviewer Model
//
// Semantics:
//   - OFF: new review requests immediately return a disabled result without
//     consuming model tokens; ordinary tools and the native safety
//     protections are unaffected either way. The switch is hot: the next
//     review request sees the new state. In-flight reviews keep running with
//     the model they started with — the switch never discards a result.
//   - Model hot-switch: strictly validated `provider/model` refs. The new
//     selection takes effect on the NEXT review request; an in-flight review
//     completes with the model captured at its start, and recorded rounds
//     keep the model name they actually executed with.
//   - Model catalog: resolved from the OpenCode host context
//     (`hostContext.models` / `hostContext.providers`). No second catalog is
//     maintained. When the host catalog is unavailable the controller
//     degrades to the current default model list and never throws.

import fs from "node:fs";
import path from "node:path";
import { DEFAULT_REVIEWER_MODEL, splitModel } from "./reviewer.js";

export function getControlsFilePath(customDir = null) {
  if (customDir) return path.join(customDir, ".opencode", "inline-reviewer", "controls.json");
  return path.join(process.cwd(), ".opencode", "inline-reviewer", "controls.json");
}

export function readControlsFromFile(filePath) {
  try {
    if (fs.existsSync(filePath)) {
      const data = JSON.parse(fs.readFileSync(filePath, "utf8"));
      return data;
    }
  } catch {
    // ignore
  }
  return null;
}

export function writeControlsToFile(filePath, data) {
  try {
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    fs.writeFileSync(filePath, JSON.stringify(data, null, 2), "utf8");
  } catch {
    // ignore
  }
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/**
 * Collect `provider/model` refs from one catalog node.
 *
 * Accepted shapes (recursively):
 *   - a flat `provider/model` string,
 *   - a bare model ID string (resolved against the enclosing provider key),
 *   - a model object `{ id | name | model, providerID | providerId | provider }`,
 *   - a wrapper object with a `models` list,
 *   - an array of the above,
 *   - a map `{ [providerID]: <node> }`.
 *
 * Bare strings without a provider context are skipped: an unresolvable ref
 * is dropped rather than presented (SPEC_AMENDMENT.md §13 — no second
 * catalog, no invented model names).
 *
 * @param {unknown} node catalog node
 * @param {Set<string>} refs accumulator
 * @param {string | null} [provider] enclosing provider key
 */
function collectModelRefs(node, refs, provider = null) {
  if (node === null || node === undefined) return;

  if (typeof node === "string") {
    const value = node.trim();
    if (value.length === 0) return;
    if (value.includes("/")) {
      refs.add(value);
    } else if (provider && provider.length > 0) {
      refs.add(`${provider}/${value}`);
    }
    return;
  }

  if (Array.isArray(node)) {
    for (const item of node) collectModelRefs(item, refs, provider);
    return;
  }

  if (!isPlainObject(node)) return;

  // Wrapper node: { models: <node> }
  if (node.models !== undefined) {
    collectModelRefs(node.models, refs, provider);
  }

  // Only treat as a model node if it's NOT a provider container that has a `models` field
  if (node.models === undefined) {
    const id =
      typeof node.id === "string"
        ? node.id
        : typeof node.name === "string"
          ? node.name
          : typeof node.model === "string"
            ? node.model
            : null;
    const ownProvider =
      typeof node.providerID === "string"
        ? node.providerID
        : typeof node.providerId === "string"
          ? node.providerId
          : typeof node.provider === "string"
            ? node.provider
            : null;

    if (id && (id.includes("/") || (ownProvider && ownProvider.length > 0))) {
      if (id.includes("/")) {
        refs.add(id);
      } else if (ownProvider !== id) {
        refs.add(`${ownProvider}/${id}`);
      }
    } else if (id && provider && provider.length > 0 && id !== provider) {
      refs.add(`${provider}/${id}`);
    }
  }

  // Map node: { [providerID]: <node> } — any value that is itself a list or
  // wrapper object is walked with the key as the provider.
  for (const [key, value] of Object.entries(node)) {
    if (key === "models" || key === "id" || key === "name" || key === "providerID" || key === "providerId" || key === "provider" || key === "model") {
      continue; // already handled above
    }
    if (Array.isArray(value) || isPlainObject(value)) {
      collectModelRefs(value, refs, provider ?? key);
    }
  }
}

/**
 * Create the runtime review controller.
 *
 * @param {object} [options]
 * @param {boolean} [options.initialEnabled] initial state of the Review
 *   ON/OFF switch (default: `true`)
 * @param {string} [options.initialModel] initial reviewer model ref
 *   (unset unless explicitly configured); validated eagerly — a
 *   misconfiguration fails loud at construction
 * @param {object | Function | null} [options.hostContext] OpenCode host
 *   context source for model-catalog discovery; may be a value or a lazy
 *   provider function `() => hostContext`
 * @returns {{
 *   isReviewEnabled: () => boolean,
 *   setReviewEnabled: (value: boolean) => boolean,
 *   getReviewerModel: () => string,
 *   setReviewerModel: (model: string) => string,
 *   hasExplicitModel: () => boolean,
 *   discoverAvailableModels: (hostContext?: object | null) => string[],
 * }}
 */
export function createReviewControls({
  initialEnabled = true,
  initialModel = DEFAULT_REVIEWER_MODEL,
  hostContext = null,
  persist = false,
  controlsPath = null,
} = {}) {
  if (initialModel !== undefined) splitModel(initialModel); // explicit configuration errors fail loud
  /** Resolve the host context for a discovery call (explicit arg wins). */
  function resolveHostContext(explicit) {
    if (explicit !== undefined && explicit !== null) return explicit;
    const bound = hostContext;
    if (typeof bound === "function") {
      try {
        return bound();
      } catch {
        return null;
      }
    }
    return bound ?? null;
  }

  function resolveFilePath() {
    if (controlsPath) return controlsPath;
    const ctx = resolveHostContext();
    if (ctx && typeof ctx.directory === "string" && ctx.directory.length > 0) {
      const workspacePath = getControlsFilePath(ctx.directory);
      if (fs.existsSync(workspacePath)) return workspacePath;
      const cwdPath = getControlsFilePath();
      if (fs.existsSync(cwdPath)) return cwdPath;
      return workspacePath;
    }
    return getControlsFilePath();
  }

  let enabled = initialEnabled !== false;
  let model = initialModel;
  // Explicit review-model selection (the TUI review picker writes `model`
  // into the controls file; see controls.json contract). `null` means the
  // user has not explicitly chosen a review model, so the review inherits
  // the invoking session's model (gateway-level resolution). A plain
  // ON/OFF toggle must NOT fabricate an explicit selection.
  let explicitModel = null;

  const shouldSync = Boolean(persist || controlsPath);

  if (shouldSync) {
    const existing = readControlsFromFile(resolveFilePath());
    if (existing) {
      if (typeof existing.enabled === "boolean") enabled = existing.enabled;
      if (typeof existing.model === "string") {
        try {
          splitModel(existing.model);
          model = existing.model;
          explicitModel = existing.model;
        } catch {
          explicitModel = null;
          model = initialModel;
        }
      } else {
        explicitModel = null;
        model = initialModel;
      }
    }
  }

  function syncToFile() {
    if (shouldSync) {
      writeControlsToFile(resolveFilePath(), {
        enabled,
        ...(explicitModel ? { model: explicitModel } : {}),
      });
    }
  }

  function syncFromFile() {
    if (shouldSync) {
      const data = readControlsFromFile(resolveFilePath());
      if (data) {
        if (typeof data.enabled === "boolean") enabled = data.enabled;
        if (typeof data.model === "string") {
          try {
            splitModel(data.model);
            model = data.model;
            explicitModel = data.model;
          } catch {
            explicitModel = null;
            model = initialModel;
          }
        } else {
          explicitModel = null;
          model = initialModel;
        }
      }
    }
  }

  return {
    /** Whether new review requests dispatch to the reviewer model. */
    isReviewEnabled: () => {
      syncFromFile();
      return enabled;
    },

    /**
     * Hot-toggle the Review ON/OFF switch. Affects the NEXT review request
     * immediately; in-flight reviews are not touched.
     * @param {boolean} value
     * @returns {boolean} the new state
     */
    setReviewEnabled(value) {
      enabled = value !== false;
      syncToFile();
      return enabled;
    },

    /** The reviewer model ref currently selected. */
    getReviewerModel: () => {
      syncFromFile();
      return model;
    },

    /**
     * Hot-switch the reviewer model. Strictly validates the `provider/model`
     * format and throws {@link TypeError} on invalid refs. Takes effect on
     * the next review request; in-flight reviews keep their captured model.
     * @param {string} newModel
     * @returns {string} the new model ref
     */
    setReviewerModel(newModel) {
      if (typeof newModel !== "string") {
        throw new TypeError(
          `reviewer model must use the 'provider/model' format, got: ${JSON.stringify(newModel)}`,
        );
      }
      splitModel(newModel); // throws TypeError on invalid refs
      model = newModel;
      explicitModel = newModel;
      syncToFile();
      return model;
    },

    /**
     * Clear explicit review model selection, reverting to invoking session inheritance.
     */
    clearReviewerModel() {
      explicitModel = null;
      model = initialModel;
      syncToFile();
      return model;
    },

    /**
     * Whether the user explicitly selected a review model (via the review
     * picker). When false, reviews inherit the invoking session's model.
     * Reads the controls file, so picker writes made outside this process
     * are honored.
     */
    hasExplicitModel: () => {
      syncFromFile();
      return explicitModel !== null;
    },

    /**
     * Discover the available native model refs from the OpenCode host
     * catalog (`hostContext.models` / `hostContext.providers`).
     *
     * Graceful degradation: when the host is unavailable or yields no
     * resolvable refs, the current default model list is returned — this
     * function never throws.
     *
     * @param {object | null} [explicitContext] host context for this call;
     *   falls back to the controller's bound `hostContext`
     * @returns {string[]} deduplicated `provider/model` refs
     */
    discoverAvailableModels(explicitContext = null) {
      try {
        const source = resolveHostContext(explicitContext);
        if (isPlainObject(source)) {
          const refs = new Set();
          collectModelRefs(source.models, refs);
          collectModelRefs(source.providers, refs);
          if (refs.size > 0) return [...refs];
        }
      } catch {
        // Never throw: discovery degrades to the default model list.
      }
      return model ? [model] : [];
    },
  };
}
