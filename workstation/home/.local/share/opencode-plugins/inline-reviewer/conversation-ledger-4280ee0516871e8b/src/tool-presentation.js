// Mechanical human-readable presentation for investigation tools (R5.3.1).
//
// Pure structural formatting ONLY — no LLM calls, no semantic
// classification, no guessing at importance. Each adapter reads well-known
// structural fields (tool name, input object, output text, status) and
// renders one glanceable line for the "Checked" section of the expanded
// Reviewing block. The exact raw input/output remains available through
// the raw-evidence layer; these adapters never replace it, they front it.
//
// Every adapter is defensive: unknown shapes fall back to a generic
// "<name> · <status>" line and never throw.

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function stringOf(value) {
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return "";
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function basename(filePath) {
  const text = String(filePath ?? "");
  if (!text) return "";
  const parts = text.split("/");
  return parts[parts.length - 1] || text;
}

/**
 * Compact display path: full when short, otherwise the last two segments
 * (e.g. "/very/long/path/src/foo.js" → "src/foo.js"). Mechanical only.
 */
function displayPath(filePath) {
  const text = String(filePath ?? "").replace(/^\.\//, "");
  if (!text) return "";
  if (text.length <= 28) return text;
  const parts = text.split("/");
  if (parts.length < 2) return text;
  return parts.slice(-2).join("/");
}

function firstMatch(text, patterns) {
  for (const pattern of patterns) {
    const match = text.match(pattern);
    if (match) return match;
  }
  return null;
}

/** Count output lines that look like file paths (glob results). */
function countPathLines(output) {
  let count = 0;
  for (const line of output.split("\n")) {
    const trimmed = line.trim();
    if (trimmed.length > 0 && /^[^:\s]+\.(js|ts|tsx|jsx|json|md|py|sh|css|html|yaml|yml|go|rs|java|c|cpp|h)\b/.test(trimmed)) {
      count += 1;
    }
  }
  return count;
}

/**
 * Render one human-readable line for an investigation tool invocation.
 *
 * @param {object} invocation
 * @param {string} invocation.name tool name (e.g. "read", "grep")
 * @param {string} [invocation.status] execution status
 * @param {object | string} [invocation.input] tool input (args)
 * @param {object | string} [invocation.output] tool output/result
 * @param {string} [invocation.error] tool error text
 * @returns {string} one display line, never empty, never throws
 */
export function formatToolHumanLine(invocation = {}) {
  const name = String(invocation.name ?? "tool");
  const status = String(invocation.status ?? "completed");
  const input = invocation.input;
  const output = stringOf(invocation.output);
  const error = typeof invocation.error === "string" ? invocation.error : "";
  const inputObj = isPlainObject(input) ? input : null;

  if (error) {
    // Failed invocations render one clean muted line; the error itself
    // stays in the raw-evidence layer.
    return `${String(name).replace(/^\$\s*/, "")} · failed`;
  }

  switch (name) {
    case "read": {
      const path = displayPath(inputObj?.path ?? inputObj?.filePath ?? "");
      const range = firstMatch(output, [/lines (\d+)-(\d+)/i]);
      if (range) {
        const n = Number(range[2]) - Number(range[1]) + 1;
        return `Read \`${path || "file"}\` · ${n} line${n === 1 ? "" : "s"} inspected`;
      }
      const lines = output.split("\n").filter((l) => l.trim().length > 0).length;
      return `Read \`${path || "file"}\`${lines > 0 ? ` · ${lines} line${lines === 1 ? "" : "s"} inspected` : ""}`;
    }
    case "grep": {
      const pattern = inputObj?.pattern ?? inputObj?.query ?? "";
      const found = firstMatch(output, [/Found (\d+) matches?/i, /(\d+) matches?/i]);
      if (found) {
        return `Searched \`${pattern || "pattern"}\` · ${found[1]} match${found[1] === "1" ? "" : "es"}`;
      }
      return `Searched \`${pattern || "pattern"}\``;
    }
    case "glob": {
      const pattern = inputObj?.pattern ?? "";
      const n = countPathLines(output);
      return `Found ${n || "?"} matching file${n === 1 ? "" : "s"}${pattern ? ` for \`${pattern}\`` : ""}`;
    }
    case "trace_find": {
      const found = firstMatch(output, [/(\d+) (?:matching )?(?:records?|results?)/i]);
      return `Historical evidence search${found ? ` · ${found[1]} matching record${found[1] === "1" ? "" : "s"}` : ""}`;
    }
    case "trace_expand": {
      const bytes = firstMatch(output, [/(\d+)\/(\d+) bytes/i, /(\d+) bytes/i]);
      const verified = /hash[_ -]?verified\s*:\s*true/i.test(output) || /sha-256 verified/i.test(output);
      const parts = ["Historical evidence restored"];
      if (verified) parts.push("SHA-256 verified");
      if (bytes) parts.push(`${bytes[1]} bytes`);
      return parts.join(" · ");
    }
    case "shell":
    case "bash": {
      const exit = firstMatch(output, [/exit(?:ed with)? code (\d+)/i, /exit code (\d+)/i]);
      const command = inputObj?.command ?? inputObj?.cmd ?? "";
      if (exit) {
        return `Shell \`${String(command).slice(0, 40)}\` · exit ${exit[1]}`;
      }
      return `Shell command · ${status}`;
    }
    case "git": {
      const files = firstMatch(output, [/(\d+) files? changed/i]);
      return `Inspected git ${inputObj?.subcommand ?? inputObj?.mode ?? "state"}${files ? ` · ${files[1]} file${files[1] === "1" ? "" : "s"} changed` : ""}`;
    }
    case "review_context_search": {
      const found = firstMatch(output, [/(\d+) matching messages?/i, /"total":\s*(\d+)/i]);
      return `Searched worker session${found ? ` · ${found[1]} matching message${found[1] === "1" ? "" : "s"}` : ""}`;
    }
    case "review_context_expand": {
      const id = inputObj?.messageID ?? "";
      return `Opened session message \`${String(id).slice(0, 24)}\` · exact content`;
    }
    default: {
      return label(name, inputObj, output);
    }
  }
}

function label(name, inputObj, output) {
  const display = name.replace(/^\$\s*/, "");
  if (inputObj?.path) {
    return `${display} \`${displayPath(inputObj.path)}\` · done`;
  }
  if (output && output.trim().length > 0) {
    return `${display} · done`;
  }
  return `${display} · completed`;
}

/**
 * Normalize a reviewer tool trace entry (various historical shapes) into
 * the invocation shape consumed by {@link formatToolHumanLine}.
 *
 * @param {object | string} entry tool trace entry
 * @returns {{name: string, status: string, input: object | string | null,
 *            output: string, error: string}}
 */
export function normalizeToolInvocation(entry) {
  if (typeof entry === "string") {
    return { name: entry, status: "completed", input: null, output: "", error: "" };
  }
  if (!isPlainObject(entry)) {
    return { name: "tool", status: "completed", input: null, output: "", error: "" };
  }
  const state = isPlainObject(entry.state) ? entry.state : {};
  const name = String(entry.name ?? entry.tool ?? "tool");
  return {
    name,
    status: String(state.status ?? entry.status ?? "completed"),
    input: state.input ?? entry.input ?? entry.args ?? null,
    output: stringOf(state.output ?? entry.output ?? state.content ?? entry.content),
    error: typeof state.error === "string" ? state.error : typeof entry.error === "string" ? entry.error : "",
  };
}

/**
 * Render the "Checked" section lines for a tool trace.
 *
 * @param {unknown[]} tools tool trace entries (mixed shapes tolerated)
 * @returns {string[]} one line per tool, prefixed with "• "
 */
export function formatCheckedLines(tools) {
  if (!Array.isArray(tools)) return [];
  return tools
    .map((entry) =>
      typeof entry === "string"
        ? `• ${entry} · completed` // historical name-only trace entry
        : `• ${formatToolHumanLine(normalizeToolInvocation(entry))}`,
    )
    .filter((line) => line.trim().length > 2);
}
